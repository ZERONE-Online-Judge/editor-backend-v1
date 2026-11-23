"""Reconcile the existing release-selected worker without interrupting work.

Runs from a private host installation, independent of repository checkouts.
The deployment/backup lock serializes decisions with worker handoffs. A disabled
sentinel and recovery-required marker always take precedence over recovery.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import syslog
import tempfile
import time
from typing import Callable

ROOT = Path('/srv/zoj-editor')
DOCKER = '/usr/bin/docker'
SERVICES = ('worker', 'worker-blue', 'worker-green')


class WatchdogError(RuntimeError):
    pass


def command(args: list[str]) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise WatchdogError('docker_unavailable') from None
    if result.returncode:
        # Never put raw command output, environment or database errors in logs.
        raise WatchdogError('docker_command_failed')
    return result.stdout.strip()


class WorkerWatchdog:
    def __init__(self, root: Path = ROOT, ops: Path | None = None,
                 command: Callable[[list[str]], str] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 hostname: Callable[[], str] = socket.gethostname):
        self.root = Path(root)
        self.ops = Path(ops) if ops else self.root / 'config/worker-watchdog'
        self.command = command or globals()['command']
        self.clock, self.sleep, self.hostname = clock, sleep, hostname
        self.previous: dict = {}
        self.detail: dict = {}
        self.check_only = False
        self.repaired = False

    def require(self, condition: bool, code: str):
        if not condition:
            raise WatchdogError(code)

    def docker(self, *args: str) -> str:
        return self.command([DOCKER, *args])

    def inspect(self, cid: str, field: str):
        try:
            return json.loads(self.docker('inspect', '--format', '{{json ' + field + '}}', cid))
        except (ValueError, TypeError):
            raise WatchdogError('invalid_container_metadata') from None

    def containers(self, service: str, all_states: bool = False) -> list[str]:
        ids = self.docker('ps', *(['-a'] if all_states else []), '-q',
                          '--filter', 'label=com.docker.compose.project=zoj-editor',
                          '--filter', 'label=com.docker.compose.service=' + service).split()
        self.require(all(re.fullmatch(r'[a-f0-9]{12,64}', cid) for cid in ids), 'invalid_container_id')
        return ids

    def read_release(self) -> dict:
        try:
            values = dict(line.split('=', 1) for line in (self.root / 'config/release.env').read_text().splitlines() if '=' in line)
        except (OSError, ValueError):
            raise WatchdogError('release_unavailable') from None
        self.require(values.get('EDITOR_DEPLOY_MODE') == 'blue-green', 'unsupported_deployment')
        service = values.get('EDITOR_WORKER_SERVICE', '')
        self.require(service in ('worker-blue', 'worker-green'), 'invalid_worker_selection')
        image = values.get('EDITOR_' + service.removeprefix('worker-').upper() + '_WORKER_IMAGE', '')
        self.require(bool(re.fullmatch(r'zoj-editor-api:[0-9a-f]{40}', image)), 'invalid_worker_image')
        return {'service': service, 'image': image}

    def paused(self) -> str | None:
        if (self.ops / 'disabled').exists():
            return 'maintenance_paused'
        if (self.root / 'config/recovery-required').exists():
            return 'deployment_recovery_required'
        return None

    def action_guard(self, selected: dict):
        self.require(not self.paused(), self.paused() or 'recovery_paused')
        self.require(self.read_release() == selected, 'release_changed')
        for service in SERVICES:
            if service != selected['service']:
                self.require(not self.containers(service), 'another_worker_running')

    def marker_status(self, cid: str, state: dict) -> dict:
        raw = self.docker('exec', cid, 'python', '-c',
            'import json;from pathlib import Path;'
            'p=Path("/tmp/editor-worker-ready");'
            'print(json.dumps({"ready_mtime":p.stat().st_mtime if p.is_file() else None,'
            '"drained":Path("/tmp/editor-worker-drained").is_file(),'
            '"activated":Path("/tmp/editor-worker-activated").is_file()}))')
        try:
            values = json.loads(raw)
            started = datetime.fromisoformat(state['StartedAt'].replace('Z', '+00:00')).timestamp()
            mtime = values.get('ready_mtime')
            ready = isinstance(mtime, (float, int)) and started <= mtime <= self.clock() and self.clock() - mtime < 60
            return {'ready': ready, 'activated': values.get('activated') is True,
                    'drained': values.get('drained') is True}
        except (ValueError, TypeError, KeyError):
            raise WatchdogError('invalid_readiness_metadata') from None

    def queue_status(self) -> dict:
        dbs = self.containers('db')
        self.require(len(dbs) == 1, 'database_not_running')
        sql = "BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; SELECT json_build_object('queued',count(*) FILTER(WHERE status='queued'),'running',count(*) FILTER(WHERE status='running'),'oldest_queued_age',COALESCE(extract(epoch from now())-min(created_at) FILTER(WHERE status='queued'),0)) FROM jobs WHERE status IN ('queued','running'); COMMIT;"
        try:
            result = json.loads(self.docker('exec', dbs[0], 'psql', '-XqAt', '-U', 'editor', '-d', 'editor', '-v', 'ON_ERROR_STOP=1', '-c', sql))
            self.require(isinstance(result, dict), 'invalid_queue_metadata')
            return result
        except (ValueError, TypeError):
            raise WatchdogError('invalid_queue_metadata') from None

    def atomic_json(self, name: str, value: dict):
        target = self.ops / name
        self.require(not target.is_symlink(), 'unsafe_state_path')
        fd, temporary = tempfile.mkstemp(prefix='.' + name + '.', dir=self.ops)
        try:
            with os.fdopen(fd, 'w') as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(value, handle, sort_keys=True)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            parent_fd = os.open(self.ops, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def load_state(self):
        path = self.ops / 'state.json'
        self.require(not path.is_symlink(), 'unsafe_state_path')
        if not path.exists():
            self.previous = {}
            return
        try:
            self.previous = json.loads(path.read_text())
            self.require(isinstance(self.previous, dict), 'invalid_state')
        except (OSError, ValueError):
            raise WatchdogError('invalid_state') from None

    def budget(self, cid: str, image_id: str):
        key = cid + ':' + image_id
        if self.previous.get('budget_key') == key:
            for field in ('start_attempts', 'last_start_at', 'next_start_at'):
                self.detail[field] = self.previous.get(field, 0)
        else:
            self.detail.update(start_attempts=0, last_start_at=0, next_start_at=0)
        self.detail['budget_key'] = key

    def reserve_start(self):
        now = self.clock()
        attempts = self.detail['start_attempts']
        if attempts >= 3 and now - self.detail['last_start_at'] >= 1800:
            attempts = 0
        self.require(now >= self.detail['next_start_at'], 'restart_backoff')
        self.require(attempts < 3, 'restart_backoff')
        attempts += 1
        self.detail.update(start_attempts=attempts, last_start_at=now,
                           next_start_at=now + (1800 if attempts >= 3 else 60 * 2 ** (attempts - 1)))
        # Persist the attempt before starting; a crash or overlapping cron tick
        # cannot reset the retry budget. The deployment lock is still held.
        self.atomic_json('state.json', {**self.detail, 'last_run': now, 'code': 'starting_worker', 'healthy': False})

    def wait_ready(self, cid: str, seconds: int = 45) -> tuple[dict, dict]:
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            state = self.inspect(cid, '.State')
            self.require(state.get('Running') is True and not state.get('Paused') and not state.get('Restarting'), 'worker_start_failed')
            markers = self.marker_status(cid, state)
            if markers['ready']:
                return state, markers
            self.sleep(2)
        raise WatchdogError('worker_not_ready')

    def reconcile(self) -> dict:
        selected = self.read_release()
        self.detail.update(selected)
        self.action_guard(selected)
        ids = self.containers(selected['service'], all_states=True)
        self.require(len(ids) == 1, 'selected_worker_missing_or_duplicated')
        cid = ids[0]
        self.detail['container'] = cid
        self.require(self.inspect(cid, '.Config.Image') == selected['image'], 'worker_image_mismatch')
        actual = self.inspect(cid, '.Image')
        # Frontend deployments may rebuild the same backend SHA tag while the
        # worker deliberately retains its original immutable image. Start only
        # this existing container; never resolve the mutable tag to recreate it.
        self.require(isinstance(actual, str) and bool(re.fullmatch(r'sha256:[0-9a-f]{64}', actual)), 'worker_image_digest_mismatch')
        self.detail['runtime_image_id'] = actual
        self.require(self.inspect(cid, '.Config.Cmd') == ['python', '-m', 'app.worker'], 'worker_command_mismatch')
        self.require(self.inspect(cid, '.Config.Entrypoint') in (None, []), 'worker_entrypoint_mismatch')
        labels = self.inspect(cid, '.Config.Labels')
        self.require(labels.get('com.docker.compose.project') == 'zoj-editor' and labels.get('com.docker.compose.service') == selected['service'], 'worker_ownership_mismatch')
        self.budget(cid, actual)
        state = self.inspect(cid, '.State')
        self.require(not state.get('Paused') and not state.get('Restarting'), 'worker_paused_or_restarting')
        self.require(state.get('Status') in ('running', 'exited', 'created'), 'unexpected_worker_state')
        started = False
        if not state.get('Running'):
            if self.check_only:
                return self.result('worker_stopped', False)
            # Database readiness and all ownership/selection gates must pass
            # before consuming a retry or changing the container state.
            self.queue_status()
            self.action_guard(selected)
            self.reserve_start()
            self.docker('start', cid)
            started = self.repaired = True
            state, markers = self.wait_ready(cid)
        else:
            markers = self.marker_status(cid, state)
        self.detail['markers'] = markers
        if not markers['ready']:
            # A busy live worker is never killed merely because health is stale.
            return self.result('worker_not_ready', False)
        if markers['drained']:
            if markers['activated'] and not started:
                # An operator's explicit drain is distinct from a newly started
                # paused candidate. Use the disabled sentinel for maintenance.
                return self.result('operator_drained', False)
            if self.check_only:
                return self.result('worker_needs_activation', False)
            self.action_guard(selected)
            self.docker('kill', '--signal=SIGUSR2', cid)
            self.repaired = True
            for _ in range(15):
                self.sleep(1)
                state = self.inspect(cid, '.State')
                self.require(state.get('Running') and not state.get('Restarting') and not state.get('Paused'), 'worker_activation_failed')
                markers = self.marker_status(cid, state)
                if markers['ready'] and markers['activated'] and not markers['drained']:
                    break
            else:
                raise WatchdogError('worker_activation_failed')
            self.detail['markers'] = markers
        self.require(markers['activated'] and not markers['drained'], 'unexpected_activation_state')
        queue = self.queue_status()
        self.detail['queue'] = queue
        if queue.get('queued', 0) > 0 and queue.get('running', 0) == 0 and queue.get('oldest_queued_age', 0) > 120:
            return self.result('queue_stalled', False)
        # A brief successful start must not erase crash-loop protection. Only
        # thirty minutes of uninterrupted uptime restores the start budget.
        started_at = datetime.fromisoformat(state['StartedAt'].replace('Z', '+00:00')).timestamp()
        if self.clock() - started_at >= 1800:
            self.detail.update(start_attempts=0, last_start_at=0, next_start_at=0)
        return self.result('recovered' if self.repaired else 'healthy', True)

    def result(self, code: str, healthy: bool) -> dict:
        budget = {k: self.previous[k] for k in ('budget_key', 'start_attempts', 'last_start_at', 'next_start_at') if k in self.previous}
        return {**budget, **self.detail, 'last_run': self.clock(), 'code': code, 'healthy': healthy, 'repaired': self.repaired}

    def record(self, result: dict):
        self.atomic_json('state.json', result)
        log = self.ops / 'watchdog.log'
        rotated = self.ops / 'watchdog.log.1'
        self.require(not log.is_symlink() and not rotated.is_symlink(), 'unsafe_log_path')
        changed = result['code'] != self.previous.get('code') or result.get('repaired') or not log.exists()
        if changed:
            if log.exists() and log.stat().st_size > 1024 * 1024:
                os.replace(log, rotated)
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'a') as handle:
                handle.write(json.dumps(result, sort_keys=True) + '\n')
            try:
                syslog.openlog('zoj-editor-worker-watchdog', syslog.LOG_PID, syslog.LOG_DAEMON)
                syslog.syslog(syslog.LOG_INFO if result['healthy'] else syslog.LOG_ERR, json.dumps(result, sort_keys=True))
            except OSError:
                pass

    def run(self, check_only: bool = False) -> dict:
        self.check_only = check_only
        lock_fd = None
        locked = False
        state_loaded = False
        try:
            try:
                self.require(self.hostname() == 'zoj-editor', 'unexpected_host')
                self.require(self.ops.is_dir() and not self.ops.is_symlink(), 'private_installation_missing')
                info = self.ops.stat()
                self.require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0, 'unsafe_installation_permissions')
                lock_fd = os.open(self.root / 'config/deploy.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    # Do not touch state while another cycle or deployment owns
                    # the lock: its persisted retry budget must remain intact.
                    return self.result('deployment_or_check_in_progress', True)
                locked = True
                # Load and save the retry budget inside the very same lock.
                self.load_state()
                state_loaded = True
                paused = self.paused()
                result = self.result(paused, paused == 'maintenance_paused') if paused else self.reconcile()
            except WatchdogError as error:
                result = self.result(str(error), False)
            except Exception:
                result = self.result('unexpected_watchdog_error', False)
            if check_only:
                result['previous_run'] = {k: self.previous.get(k) for k in ('last_run', 'code', 'healthy')}
            elif locked and state_loaded:
                try:
                    self.record(result)
                except Exception:
                    result['logging_error'] = True
                    result['healthy'] = False
            else:
                # A corrupt/symlinked state is never overwritten to reset its
                # retry budget. Emit a bounded error through host syslog.
                try:
                    syslog.openlog('zoj-editor-worker-watchdog', syslog.LOG_PID, syslog.LOG_DAEMON)
                    syslog.syslog(syslog.LOG_ERR, result['code'])
                except OSError:
                    pass
            return result
        finally:
            if lock_fd is not None:
                os.close(lock_fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Inspect without starting or resuming workers')
    parser.add_argument('--cron', action='store_true', help='Run one automatic recovery cycle (default)')
    args = parser.parse_args()
    watchdog = WorkerWatchdog()
    result = watchdog.run(check_only=args.check)
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if result['healthy'] else 1


if __name__ == '__main__':
    sys.exit(main())
