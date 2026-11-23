"""Resume only the worker selected by the existing production release.

No image builds, container recreation, traffic changes or queue edits. Executed
under the normal deployment lock by the production runner during recovery.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

ROOT = Path('/srv/zoj-editor')
SERVICES = ('worker', 'worker-blue', 'worker-green')


def run(*args: str) -> str:
    return subprocess.check_output(args, text=True, timeout=20).strip()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def containers(service: str, *, all_states: bool = False) -> list[str]:
    return run('docker', 'ps', *(['-a'] if all_states else []), '-q',
               '--filter', 'label=com.docker.compose.project=zoj-editor',
               '--filter', 'label=com.docker.compose.service=' + service).split()


def field(container: str, template: str):
    return json.loads(run('docker', 'inspect', '--format', '{{json ' + template + '}}', container))


def markers(container: str) -> dict:
    return json.loads(run('docker', 'exec', container, 'python', '-c',
        'import json,time;from pathlib import Path;from datetime import datetime;'
        'started=datetime.fromisoformat("' + field(container, '.State.StartedAt').replace('Z', '+00:00') + '").timestamp();'
        'p=Path("/tmp/editor-worker-ready");'
        'print(json.dumps({"ready":p.is_file() and started<=p.stat().st_mtime<=time.time() and time.time()-p.stat().st_mtime<60,'
        '"drained":Path("/tmp/editor-worker-drained").is_file(),'
        '"activated":Path("/tmp/editor-worker-activated").is_file()}))'))


def main():
    require(run('hostname') == 'zoj-editor', 'Unexpected production host')
    require(not (ROOT / 'config/recovery-required').exists(), 'Reconcile the pending deployment recovery first')
    release = dict(line.split('=', 1) for line in (ROOT / 'config/release.env').read_text().splitlines() if '=' in line)
    service = release.get('EDITOR_WORKER_SERVICE')
    require(service in ('worker-blue', 'worker-green'), 'Expected an existing blue/green release')
    slot = service.removeprefix('worker-')
    expected_image = release.get('EDITOR_' + slot.upper() + '_WORKER_IMAGE', '')
    require(bool(re.fullmatch(r'zoj-editor-api:[0-9a-f]{40}', expected_image)), 'Invalid pinned worker image')
    ids = containers(service, all_states=True)
    require(len(ids) == 1, 'The selected worker container must already exist exactly once')
    container = ids[0]
    require(field(container, '.Config.Image') == expected_image, 'Worker image differs from the selected release')
    require(field(container, '.Config.Cmd') == ['python', '-m', 'app.worker'], 'Unexpected worker entry command')
    labels = field(container, '.Config.Labels')
    require(labels.get('com.docker.compose.project') == 'zoj-editor' and labels.get('com.docker.compose.service') == service, 'Container ownership mismatch')
    for other in SERVICES:
        if other != service:
            require(not containers(other), 'Another worker is running; stop and inspect before resuming')
    state = field(container, '.State')
    print(json.dumps({'selected_worker': service, 'container': container, 'image': expected_image,
        'before': {k: state.get(k) for k in ('Status', 'ExitCode', 'OOMKilled', 'Error', 'StartedAt', 'FinishedAt')},
        'restart_policy': field(container, '.HostConfig.RestartPolicy'),
        'created_at': field(container, '.Created')}), flush=True)
    require(state['Status'] in ('running', 'exited', 'created'), 'Unexpected worker state; refusing to change it')
    dbs = containers('db')
    require(len(dbs) == 1, 'Expected one running database')
    def queue_snapshot():
        sql = "BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; SELECT status,count(*) FROM jobs GROUP BY status ORDER BY status; SELECT left(id,8),kind,status,created_at,heartbeat_at,finished_at FROM jobs WHERE status IN ('queued','running') OR created_at > extract(epoch from now())-7200 ORDER BY created_at DESC LIMIT 12; COMMIT;"
        return run('docker', 'exec', dbs[0], 'psql', '-XqAt', '-U', 'editor', '-d', 'editor', '-v', 'ON_ERROR_STOP=1', '-c', sql)
    print(json.dumps({'queue_before': queue_snapshot()}), flush=True)
    if state['Status'] != 'running':
        print(json.dumps({'action': 'start_existing_selected_worker'}), flush=True)
        run('docker', 'start', container)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        require(field(container, '.State.Running'), 'Worker exited during startup; inspect its logs')
        result = markers(container)
        if result['ready']:
            break
        time.sleep(2)
    else:
        raise RuntimeError('Worker did not become ready within 90 seconds')
    if result['drained']:
        # A resume is only sent to the release-selected worker after all other
        # consumers have been ruled out. The token persists container restarts.
        print(json.dumps({'action': 'resume_selected_worker'}), flush=True)
        run('docker', 'kill', '--signal=SIGUSR2', container)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = markers(container)
        if result['ready'] and result['activated'] and not result['drained']:
            break
        time.sleep(1)
    else:
        raise RuntimeError('Selected worker is not active after recovery')
    print(json.dumps({'worker_after': result}), flush=True)
    for index in range(4):
        print(json.dumps({'queue_after_seconds': index * 10, 'snapshot': queue_snapshot()}), flush=True)
        if index < 3:
            time.sleep(10)


if __name__ == '__main__':
    main()
