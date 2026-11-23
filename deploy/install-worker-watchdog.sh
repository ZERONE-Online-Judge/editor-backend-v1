#!/usr/bin/env bash
# Install the reviewed worker watchdog without changing application releases.
set -Eeuo pipefail
umask 077
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec /usr/bin/python3 - "$script_dir" "$@" <<'PY'
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path('/srv/zoj-editor')
EXPECTED_USER = 'editor-runner'
EXPECTED_UID = 999
BEGIN = '# BEGIN ZOJ EDITOR WORKER WATCHDOG'
END = '# END ZOJ EDITOR WORKER WATCHDOG'
CRONTAB = '/usr/bin/crontab'
DOCKER = '/usr/bin/docker'


class InstallerError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise InstallerError(message)


def command(*args, data=None):
    return subprocess.run(args, input=data, text=True, capture_output=True,
                          timeout=20, env={**os.environ, 'LC_ALL': 'C'})


def private_directory(path, *, create=False):
    if create and not path.exists() and not path.is_symlink():
        path.mkdir(mode=0o700)
    details = path.lstat()
    require(stat.S_ISDIR(details.st_mode) and not path.is_symlink(),
            'Expected a real deployment directory: ' + str(path))
    require(details.st_uid in {0, os.getuid()} and not details.st_mode & 0o002,
            'Deployment directory has an unexpected owner or permissions')
    if path == ROOT / 'config' / 'worker-watchdog':
        require(details.st_uid == os.getuid(), 'The watchdog directory must belong to the runner')
        os.chmod(path, 0o700)


def regular_source(path):
    details = path.lstat()
    require(stat.S_ISREG(details.st_mode) and not path.is_symlink(),
            'Only regular reviewed source files can be installed')
    require(details.st_uid == os.getuid(), 'Reviewed source must belong to the runner')
    return path.read_bytes()


def existing_file(path):
    if not path.exists() and not path.is_symlink():
        return None
    details = path.lstat()
    require(stat.S_ISREG(details.st_mode) and not path.is_symlink() and
            details.st_uid == os.getuid() and not details.st_mode & 0o077,
            'Existing watchdog files must be private regular runner-owned files')
    return path.read_bytes()


def atomic_write(path, content):
    existing_file(path)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def merge_crontab(current, *, enabled):
    remaining = []
    inside = False
    blocks = 0
    for line in current.splitlines(keepends=True):
        marker = line.strip()
        if marker == BEGIN:
            require(not inside and blocks == 0, 'Duplicate watchdog crontab block; inspect it manually')
            inside = True
            blocks += 1
        elif marker == END:
            require(inside, 'Unmatched watchdog crontab marker; inspect it manually')
            inside = False
        elif not inside:
            remaining.append(line)
    require(not inside, 'Incomplete watchdog crontab block; inspect it manually')
    result = ''.join(remaining)
    if not enabled:
        return result
    if result and not result.endswith('\n'):
        result += '\n'
    # Commands and paths are constants: no revision, checkout path, user input,
    # shell environment assignment or global cron setting is interpolated.
    executable = '/srv/zoj-editor/config/worker-watchdog/worker_watchdog.py'
    invocation = ('/usr/bin/env PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin '
                  '/usr/bin/python3 ' + executable + ' --cron >/dev/null 2>&1')
    return result + BEGIN + '\n@reboot ' + invocation + '\n* * * * * ' + invocation + '\n' + END + '\n'


def read_crontab():
    result = command(CRONTAB, '-l')
    if result.returncode == 0:
        return result.stdout
    require(result.returncode == 1 and
            result.stderr.strip() == 'no crontab for ' + EXPECTED_USER,
            'Cannot read the existing crontab; no entries were replaced')
    return ''


@contextlib.contextmanager
def deployment_lock():
    path = ROOT / 'config' / 'deploy.lock'
    descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        details = os.fstat(descriptor)
        require(stat.S_ISREG(details.st_mode), 'The deployment lock must be a regular file')
        deadline = time.monotonic() + 120
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                require(time.monotonic() < deadline, 'Another deployment or backup holds the lock')
                time.sleep(0.25)
        yield
    finally:
        os.close(descriptor)


def main(arguments):
    require(len(arguments) == 2, 'Usage: install-worker-watchdog.sh <40-character Git SHA> | --remove')
    source_dir, operation = Path(arguments[0]), arguments[1]
    remove = operation == '--remove'
    require(remove or bool(re.fullmatch('[a-f0-9]{40}', operation)), 'An exact reviewed Git SHA is required')
    require(socket.gethostname() == 'zoj-editor', 'Unexpected production host')
    require(os.getuid() == EXPECTED_UID and pwd.getpwuid(os.getuid()).pw_name == EXPECTED_USER,
            'Run this installer as the dedicated editor-runner account')
    if not remove:
        require(command(DOCKER, 'info', '--format', '{{.ServerVersion}}').returncode == 0,
                'The runner must have access to the existing Docker daemon')
    for path in (ROOT, ROOT / 'config'):
        private_directory(path)
    with deployment_lock():
        require(not (ROOT / 'config' / 'recovery-required').exists(),
                'Reconcile the pending deployment recovery before installing a watchdog')
        destination = ROOT / 'config' / 'worker-watchdog'
        private_directory(destination, create=True)
        before = read_crontab()
        after = merge_crontab(before, enabled=not remove)
        if remove:
            if after != before:
                result = command(CRONTAB, '-', data=after)
                require(result.returncode == 0, 'Could not remove the managed cron block')
            print('Removed only the managed watchdog cron entries; application containers were not changed.')
            return
        sources = {
            'worker_watchdog.py': regular_source(source_dir / 'worker_watchdog.py'),
            'install-worker-watchdog.sh': regular_source(source_dir / 'install-worker-watchdog.sh'),
        }
        compile(sources['worker_watchdog.py'], 'worker_watchdog.py', 'exec')
        sources['manifest.json'] = (json.dumps({
            'revision': operation,
            'sha256': {name: hashlib.sha256(content).hexdigest() for name, content in sources.items()},
        }, indent=2, sort_keys=True) + '\n').encode()
        # Retain private review/rollback evidence without logging other jobs.
        atomic_write(destination / 'crontab.before', before.encode())
        previous = {name: existing_file(destination / name) for name in sources}
        try:
            for name, content in sources.items():
                atomic_write(destination / name, content)
            require(read_crontab() == before, 'The crontab changed during installation; retry without overwriting it')
            result = command(CRONTAB, '-', data=after)
            require(result.returncode == 0, 'Could not install the managed cron block')
        except BaseException:
            for name, content in previous.items():
                target = destination / name
                if content is None:
                    with contextlib.suppress(FileNotFoundError):
                        target.unlink()
                else:
                    atomic_write(target, content)
            raise
        print(json.dumps({'installed_revision': operation, 'directory': str(destination),
                          'schedule': ['@reboot', 'every minute'], 'other_cron_entries': 'preserved'}))


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (InstallerError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
PY
