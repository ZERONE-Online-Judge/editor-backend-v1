"""Bind the vendored engine, provenance, and helper build identity."""
import hashlib
import json
from pathlib import Path
import re

from app import taskfs_docker


def test_helper_build_and_api_guard_use_same_canonical_engine():
    app = Path(taskfs_docker.__file__).resolve().parent
    record = json.loads((app / 'taskfs.provenance.json').read_text())
    sources = taskfs_docker.helper_source_hashes()
    assert record['canonical_source'] == 'judge-agent-v1/app/taskfs.py'
    assert record['canonical_patch_revision'] == 'e345289b9e7170dcdd3f1ba8e0fe2bec0d422431'
    assert sources['taskfs.py'] == record['sha256']
    dockerfile = (app.parent / 'taskfs/Dockerfile').read_text()
    for name, argument in [('taskfs.py', 'TASKFS_ENGINE_SHA'),
                           ('workspace_registry.py', 'TASKFS_REGISTRY_SHA'),
                           ('taskfs_helper.py', 'TASKFS_HELPER_SHA')]:
        declared = re.search(r'^ARG ' + argument + r'=([a-f0-9]{64})$', dockerfile, re.M)
        assert declared is not None and declared.group(1) == sources[name]
        assert sources[name] == hashlib.sha256((app / name).read_bytes()).hexdigest()
