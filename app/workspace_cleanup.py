"""Recover marked API workspaces only after their owned external work stops."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
from uuid import uuid4

from .config import get_settings
from .workspace_registry import WorkspaceRegistry

OWNER = ".editor-workspace-owner.json"
BLOCKED = "recovery.blocked"
logger = logging.getLogger("editor.workspace")


class RecoveryBlocked(RuntimeError):
    pass


def workspace_labels(root):
    root = Path(root).resolve()
    return {"zoj.editor.api.root": hashlib.sha256(str(root.parent).encode()).hexdigest(),
            "zoj.editor.api.workspace": hashlib.sha256(str(root).encode()).hexdigest()}


def register_metadata(root, transport, context):
    value = {"version": 1, "transport": transport,
             "email": context.get("email") if context else None,
             "core": False, "docker_started": False}
    # The transport's actual current Core selection is recorded before any
    # task can be sent. Credentials never enter this metadata file.
    if transport == "agent":
        from . import core_judge
        value["core"] = core_judge.enabled()
    descriptor = os.open(Path(root)/OWNER, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(value, output)


def mark_docker_started(root):
    path = Path(root)/OWNER
    value = json.loads(path.read_text())
    if value.get("docker_started"):
        return
    value["docker_started"] = True
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _owned_containers_stopped(root):
    labels = workspace_labels(root)
    command = ["docker", "ps", "-aq", "--filter", "name=^/editor-run-"]
    for key, value in labels.items():
        command.extend(["--filter", "label="+key+"="+value])
    listing = subprocess.run(command, capture_output=True, text=True, timeout=10)
    if listing.returncode:
        return False
    for identifier in listing.stdout.split():
        if not re.fullmatch(r"[a-f0-9]{12,64}", identifier):
            return False
        removed = subprocess.run(["docker", "rm", "-fv", identifier], capture_output=True, text=True, timeout=15)
        checked = subprocess.run(["docker", "inspect", identifier], capture_output=True, text=True, timeout=10)
        missing = checked.returncode != 0 and any(text in checked.stderr.lower() for text in ("no such container", "no such object"))
        if not missing:
            return False
    return True


def cleanup_external(root):
    """Called with the registry's inactive/exclusive path lease, or by owner."""
    root = Path(root)
    # A crash can happen after registration but before mkdir, or after the
    # owner verified external cleanup and removed the folder. Neither leaves
    # executable state or a remote intent to reclaim.
    if not root.exists() and not root.is_symlink():
        return True
    marker = root/OWNER
    if not marker.is_file() or marker.is_symlink() or marker.stat().st_size > 1024:
        return False
    try:
        value = json.loads(marker.read_text())
        if value.get("version") != 1 or value.get("transport") not in {"local", "agent"}:
            return False
        if value["transport"] == "local":
            if value.get("docker_started") and not _owned_containers_stopped(root):
                return False
            from .taskfs_docker import recover_workspace
            recover_workspace(root)
            return True
        # Only the trusted immediate root gets these generated operation ZIPs.
        # Uploaded source/artifact files live in separate nested run folders.
        for path in root.glob("*.task.intent"):
            operation = path.name.removesuffix(".task.intent")
            if not re.fullmatch(r"[a-f0-9]{32}", operation):
                continue
            try:
                if value.get("core"):
                    from . import core_judge
                    receipt = core_judge.cancel(operation)
                    marker = path.read_text()
                    if marker and json.loads(marker).get("protocol") == "editor-tool-batch-v1" and not core_judge.owner_authority_closed(receipt, operation):
                        return False
                else:
                    if not isinstance(value.get("email"), str) or not value["email"]:
                        return False
                    from .zoj import remote
                    remote("DELETE", "/api/editor/judge/task-operations/"+operation,
                           SimpleNamespace(email=value["email"]), timeout=15)
            except Exception:
                return False
        for path in root.glob("*.judge.intent"):
            operation = path.name.removesuffix(".judge.intent")
            if not re.fullmatch(r"[a-f0-9]{32}", operation):
                continue
            marker = json.loads(path.read_text())
            if not value.get("core") or marker.get("protocol") != "editor-reference-batch-v1":
                return False
            from . import core_judge
            if not core_judge.owner_authority_closed(core_judge.cancel(operation), operation):
                return False
        return True
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def block(root):
    registry = WorkspaceRegistry(root)
    (registry.directory/BLOCKED).touch(mode=0o600)


def require_ready(root):
    if (Path(root)/".workspace-registry"/BLOCKED).exists():
        raise RecoveryBlocked("이전 격리 실행의 정리를 확인하고 있습니다. 잠시 후 다시 실행하세요.")


def recover(root=None):
    root = Path(root or get_settings().work_dir)
    registry = WorkspaceRegistry(root)
    result = registry.sweep(before_remove=cleanup_external)
    if result["failed"] or result["invalid"]:
        block(root)
        logger.warning("Owned workspace recovery incomplete: %s", result)
    elif not result["active"]:
        (registry.directory/BLOCKED).unlink(missing_ok=True)
    return result
