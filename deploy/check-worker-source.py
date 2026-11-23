"""Read-only comparison of selected worker COPY sources with its backend commit."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import socket
import subprocess
import tarfile

from worker_watchdog import WorkerWatchdog, WatchdogError

PREFIXES = ('app', 'replay', 'runner', 'vendor', 'migrations', 'alembic.ini', 'requirements.txt')
REPOSITORY = Path(__file__).resolve().parents[1]

# Only relative filenames and SHA256 values enter stdin. No application module
# is imported and no files, images, containers, queues or traffic are changed.
REMOTE_HASH_SCRIPT = r'''
import hashlib,json,os,stat,sys
from pathlib import Path
expected=json.load(sys.stdin)
mismatches=0
for name,digest in expected.items():
    try:
        descriptor=os.open(Path('/app')/name,os.O_RDONLY|os.O_NOFOLLOW)
        with os.fdopen(descriptor,'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('not_regular_source')
            observed=hashlib.file_digest(stream,'sha256').hexdigest()
        mismatches+=observed!=digest
    except (OSError,ValueError):
        mismatches+=1
print(json.dumps({'file_count':len(expected),'source_match':mismatches==0}))
'''


def require(condition: bool, code: str):
    if not condition:
        raise RuntimeError(code)


def archived_sources(backend_sha: str) -> dict[str, str]:
    require(bool(re.fullmatch('[a-f0-9]{40}', backend_sha)), 'invalid_backend_revision')
    identity = subprocess.run(['/usr/bin/git', '-C', str(REPOSITORY), 'cat-file', '-t', backend_sha],
                              capture_output=True, text=True, timeout=15)
    require(identity.returncode == 0 and identity.stdout.strip() == 'commit', 'backend_commit_unavailable')
    archive = subprocess.run(['/usr/bin/git', '-C', str(REPOSITORY), 'archive', '--format=tar', backend_sha, *PREFIXES],
                             capture_output=True, timeout=30)
    require(archive.returncode == 0, 'backend_source_archive_unavailable')
    manifest = {}
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode='r:') as contents:
        for member in contents:
            name = member.name.rstrip('/')
            path = PurePosixPath(name)
            require(not path.is_absolute() and '..' not in path.parts and str(path) == name and
                    any(name == prefix or name.startswith(prefix + '/') for prefix in PREFIXES),
                    'invalid_archive_source_path')
            if member.isdir():
                continue
            require(member.isfile(), 'unsupported_archive_source_type')
            stream = contents.extractfile(member)
            require(stream is not None and name not in manifest, 'invalid_archive_source_entry')
            with stream:
                manifest[name] = hashlib.file_digest(stream, 'sha256').hexdigest()
    require(all(any(name == prefix or name.startswith(prefix + '/') for name in manifest) for prefix in PREFIXES),
            'incomplete_backend_source_archive')
    return manifest


def main() -> int:
    require(socket.gethostname() == 'zoj-editor', 'unexpected_host')
    watchdog = WorkerWatchdog()
    selected = watchdog.read_release()
    ids = watchdog.containers(selected['service'], all_states=True)
    require(len(ids) == 1, 'selected_worker_missing_or_duplicated')
    container = ids[0]
    require(watchdog.inspect(container, '.Config.Image') == selected['image'], 'worker_image_mismatch')
    require(watchdog.inspect(container, '.Config.Cmd') == ['python', '-m', 'app.worker'], 'worker_command_mismatch')
    labels = watchdog.inspect(container, '.Config.Labels')
    require(isinstance(labels, dict) and labels.get('com.docker.compose.project') == 'zoj-editor' and
            labels.get('com.docker.compose.service') == selected['service'], 'worker_ownership_mismatch')
    require(watchdog.inspect(container, '.State.Running') is True, 'selected_worker_not_running')
    actual = watchdog.inspect(container, '.Image')
    require(isinstance(actual, str) and bool(re.fullmatch('sha256:[a-f0-9]{64}', actual)), 'invalid_worker_image_id')
    backend_sha = selected['image'].removeprefix('zoj-editor-api:')
    manifest = archived_sources(backend_sha)
    result = subprocess.run(['/usr/bin/docker', 'exec', '-i', container, 'python', '-c', REMOTE_HASH_SCRIPT],
                            input=json.dumps(manifest), capture_output=True, text=True, timeout=60)
    require(result.returncode == 0, 'worker_source_read_failed')
    observed = json.loads(result.stdout)
    require(isinstance(observed, dict) and observed.get('file_count') == len(manifest), 'invalid_source_comparison')
    require(watchdog.read_release() == selected and watchdog.inspect(container, '.Image') == actual,
            'worker_changed_during_audit')
    matched = observed.get('source_match') is True
    print(json.dumps({'backend_sha': backend_sha, 'file_count': len(manifest), 'source_match': matched}, sort_keys=True), flush=True)
    return 0 if matched else 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (RuntimeError, WatchdogError, OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        code = str(error) if isinstance(error, (RuntimeError, WatchdogError)) else 'source_audit_failed'
        print(json.dumps({'source_match': False, 'error': code}), flush=True)
        raise SystemExit(1) from None
