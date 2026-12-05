#!/usr/bin/env python3
"""Fail before actual SDK tests when four finite invocations cannot fit."""
import json
from pathlib import Path
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.taskfs import DEFAULT_BYTES, RECOVERY_RESERVE_BYTES
from app.taskfs_docker import OPAQUE_EXTRA_BYTES

CONCURRENT_INVOCATIONS = 4


def required_bytes():
    # Four independent 4GiB arenas + four trusted-spool 3GiB reservations,
    # retaining the canonical 2GiB recovery floor: 30GiB, not 30GB.
    return CONCURRENT_INVOCATIONS * (DEFAULT_BYTES + OPAQUE_EXTRA_BYTES) + RECOVERY_RESERVE_BYTES


def docker_root():
    result = subprocess.run(['docker', 'info', '--format', '{{.DockerRootDir}}'],
                            capture_output=True, text=True, timeout=10, check=True)
    path = Path(result.stdout.strip())
    if not path.is_absolute() or not path.is_dir():
        raise ValueError('Docker data-root is unavailable for the sandbox disk check')
    return path


def available_bytes(path):
    value = os.statvfs(path)
    return value.f_bavail * value.f_frsize


def check(paths):
    required = required_bytes()
    rows = [{'path': str(path), 'available_bytes': available_bytes(path)} for path in paths]
    return {'schema': 'zoj-sdk-ci-disk-preflight/v1',
            'concurrent_invocations': CONCURRENT_INVOCATIONS,
            'disk_bytes_per_invocation': DEFAULT_BYTES,
            'trusted_extra_bytes_per_invocation': OPAQUE_EXTRA_BYTES,
            'recovery_floor_bytes': RECOVERY_RESERVE_BYTES,
            'required_bytes': required, 'required_gib': required // 1024**3,
            'filesystems': rows,
            'passed': bool(rows) and all(row['available_bytes'] >= required for row in rows)}


def main():
    try:
        # Helper pools and private control volumes live in Docker data-root;
        # API-side bounded input/result spools live in the checkout workspace.
        result = check([docker_root(), ROOT])
        print(json.dumps(result, sort_keys=True), flush=True)
        if not result['passed']:
            print('Insufficient CI sandbox disk: four invocations require at least '
                  '30 GiB free after SDK/helper builds. No sandbox was started.', file=sys.stderr)
            return 1
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print('Cannot verify CI sandbox disk capacity: ' + type(error).__name__, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
