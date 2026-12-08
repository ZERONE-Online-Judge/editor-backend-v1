import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest

from app import core_judge, workspace_cleanup as cleanup
from app.config import get_settings
from app.sandbox import Sandbox, SandboxError
from app.workspace_registry import WorkspaceRegistry


@pytest.fixture
def owned(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "work_dir", tmp_path / "work")
    monkeypatch.setattr(settings, "execution_transport", "local")
    return settings.work_dir


def test_api_registry_is_identical_to_canonical_source_provenance():
    from app import workspace_registry
    source = Path(workspace_registry.__file__)
    value = json.loads(source.with_suffix(".provenance.json").read_text())
    assert hashlib.sha256(source.read_bytes()).hexdigest() == value["sha256"]


def test_parallel_docker_start_markers_publish_independent_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    root = tmp_path / "workspace"
    root.mkdir(mode=0o700)
    cleanup.register_metadata(root, "local", None)
    marker = root / cleanup.OWNER
    read_text = Path.read_text
    ready = threading.Barrier(16)

    def read_before_any_writer(path, *args, **kwargs):
        value = read_text(path, *args, **kwargs)
        if path == marker and threading.current_thread().name.startswith("start-marker"):
            ready.wait(timeout=5)
        return value

    monkeypatch.setattr(Path, "read_text", read_before_any_writer)
    with ThreadPoolExecutor(max_workers=16, thread_name_prefix="start-marker") as pool:
        for future in [pool.submit(cleanup.mark_docker_started, root) for _ in range(16)]:
            future.result(timeout=10)
    assert json.loads(marker.read_text()) == {
        "version": 1, "transport": "local", "email": None,
        "core": False, "docker_started": True,
    }
    assert marker.stat().st_mode & 0o777 == 0o600
    assert not list(root.glob("*.tmp"))


def test_multiple_active_sandboxes_are_preserved_without_instance_fence(owned):
    first, second = Sandbox(), Sandbox()
    try:
        assert cleanup.recover(owned) == {"removed": 0, "active": 2, "invalid": 0, "failed": 0}
        assert first.root.exists() and second.root.exists()
    finally:
        first.close()
        second.close()
    assert not list(owned.glob("editor-*"))


def test_sigkill_worker_recovers_owned_external_container_before_folder(owned, monkeypatch):
    ready = multiprocessing.get_context("fork").Event()
    def child():
        sandbox = Sandbox()
        cleanup.mark_docker_started(sandbox.root)
        (sandbox.root / "temporary").write_bytes(b"synthetic")
        ready.set()
        import signal
        signal.pause()
    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    try:
        assert ready.wait(5)
        [work] = list(owned.glob("editor-*"))
        # Another legitimate API worker cannot sweep this active lease.
        assert cleanup.recover(owned)["active"] == 1
        process.kill();process.join(timeout=5)
        calls = []
        identifier = "a" * 64
        def docker(command, **kwargs):
            calls.append(command)
            assert work.exists(), "Workspace removed before external cleanup"
            if command[1] == "ps":
                expected = cleanup.workspace_labels(work)
                assert all("label="+key+"="+value in command for key, value in expected.items())
                return subprocess.CompletedProcess(command, 0, identifier+"\n", "")
            if command[1] == "rm":
                assert command == ["docker", "rm", "-fv", identifier]
                return subprocess.CompletedProcess(command, 0, "", "")
            assert command == ["docker", "inspect", identifier]
            return subprocess.CompletedProcess(command, 1, "", "Error: No such object: "+identifier)
        monkeypatch.setattr(cleanup.subprocess, "run", docker)
        assert cleanup.recover(owned)["removed"] == 1
        assert not work.exists() and len(calls) == 3
    finally:
        if process.is_alive():
            process.kill();process.join(timeout=5)


def test_unknown_external_cleanup_blocks_new_compute_and_retains_folder(owned, monkeypatch):
    sandbox = Sandbox()
    cleanup.mark_docker_started(sandbox.root)
    monkeypatch.setattr(cleanup.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("docker", 10)))
    with pytest.raises(SandboxError):
        sandbox.close()
    assert sandbox.root.exists()
    assert cleanup.recover(owned)["failed"] == 1
    with pytest.raises(cleanup.RecoveryBlocked):
        Sandbox()
    monkeypatch.setattr(cleanup.subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(command, 0, "", ""))
    assert cleanup.recover(owned)["removed"] == 1
    fresh = Sandbox();fresh.close()


def test_remote_submission_intent_is_cancelled_before_folder_recovery(owned, monkeypatch):
    monkeypatch.setattr(get_settings(), "execution_transport", "agent")
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    registry = WorkspaceRegistry(owned)
    operation = uuid4().hex
    with registry.lease(owned / ("editor-"+uuid4().hex), "editor") as work:
        work.mkdir()
        cleanup.register_metadata(work, "agent", {"email": "synthetic@example.test"})
        (work/(operation+".task.zip")).write_bytes(b"synthetic request")
        (work/(operation+".task.intent")).touch()
    calls = []
    def unavailable(identifier):
        calls.append(identifier)
        assert work.exists()
        raise RuntimeError("Synthetic Core unavailable")
    monkeypatch.setattr(core_judge, "cancel", unavailable)
    assert cleanup.recover(owned)["failed"] == 1
    assert work.exists() and calls == [operation]
    monkeypatch.setattr(core_judge, "cancel", lambda identifier: calls.append(identifier))
    assert cleanup.recover(owned)["removed"] == 1
    assert not work.exists() and calls == [operation, operation]


def test_legacy_unmarked_folder_is_preserved(owned):
    owned.mkdir()
    legacy = owned/"editor-old-unmarked"
    legacy.mkdir()
    (legacy/"keep").write_text("never infer ownership from a prefix")
    assert cleanup.recover(owned)["removed"] == 0
    assert (legacy/"keep").read_text() == "never infer ownership from a prefix"


def test_failed_remote_cancel_retains_submit_intent_for_verified_retry(owned, monkeypatch):
    monkeypatch.setattr(get_settings(), "execution_transport", "agent")
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    submitted = []
    def submit(path, digest, operation, *args, **kwargs):
        submitted.append(operation)
        return {"id": operation, "status": "waiting"}
    monkeypatch.setattr(core_judge, "task_submit", submit)
    def cancel(_):
        raise RuntimeError("Synthetic uncertain remote cancellation")
    monkeypatch.setattr(core_judge, "cancel", cancel)
    def stopped():
        if submitted:
            raise RuntimeError("Synthetic caller cancelled")
    sandbox = Sandbox(stopped, {"email": "synthetic@example.test", "job_kind": "prepare",
                                "runtime_revision": "synthetic"})
    folder = sandbox.new_folder()
    (folder/"x.py").write_text("print(42)")
    with pytest.raises(RuntimeError, match="caller cancelled"):
        sandbox.execute(folder, ["python3", "x.py"])
    assert len(list(sandbox.root.glob("*.task.intent"))) == 1
    assert len(list(sandbox.root.glob("*.task.zip"))) == 1
    with pytest.raises(SandboxError):
        sandbox.close()
    assert sandbox.root.exists()
    stopped_operations = []
    monkeypatch.setattr(core_judge, "cancel", lambda operation: stopped_operations.append(operation))
    assert cleanup.recover(owned)["removed"] == 1
    assert stopped_operations == submitted and not sandbox.root.exists()


def test_registration_before_mkdir_crash_does_not_quarantine_empty_work(owned):
    registry = WorkspaceRegistry(owned)
    root = owned / ("editor-" + uuid4().hex)
    # Reproduce either constructor crash before mkdir or crash after verified
    # external cleanup/rmtree but before registry lease release.
    with registry.lease(root, "editor"):
        root.mkdir()
    shutil.rmtree(root)
    assert cleanup.recover(owned) == {"removed": 1, "active": 0, "invalid": 0, "failed": 0}
    cleanup.require_ready(owned)
