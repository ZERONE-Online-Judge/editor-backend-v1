import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import admission, taskfs_docker as controller
from app.config import get_settings
from app.db import Job, Problem, SessionLocal, User
from app.execution_limits import public_limits
from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST
from app.worker import claim_job


def test_account_priority_for_next_slot(problem):
    with SessionLocal() as db:
        first = db.get(Problem, problem).owner_id
        second = User(email="second@example.invalid", handle="second", display_name="two")
        db.add(second)
        db.flush()
        for number, account in enumerate([first, first, second.id]):
            db.add(Job(problem_id=problem, user_id=account, kind="verify", document={},
                       workspace_version=0, revision=0, document_hash="c"*64, created_at=number,
                       options=dict(catalog_id=CATALOG_ID, catalog_digest=CATALOG_DIGEST)))
        db.commit()
    assert [claim_job().user_id for _ in range(3)] == [first, second.id, first]


def test_installed_preparation_slots_have_distinct_scope(monkeypatch):
    settings = get_settings()
    for key, value in dict(worker_concurrency=16, preparation_slots=48, preparation_enabled=True,
                           preparation_build_slots=4).items():
        monkeypatch.setattr(settings, key, value)
    limits = public_limits(settings)
    assert limits["worker_concurrency"] == 16
    assert limits["preparation_slots"] == 48
    assert limits["preparation_build_slots"] == 4
    assert "active_jobs_per_user" not in limits
    assert limits["queued_jobs_per_user"] >= 16
    monkeypatch.setattr(settings, "preparation_enabled", False)
    assert public_limits(settings)["preparation_slots"] == 0


def test_pressure_pauses_new_claims_and_import_reservations_are_released(monkeypatch):
    from fastapi import HTTPException
    settings = SimpleNamespace(env="production", data_dir=Path("/data"),
                               max_archive_bytes=2*admission.GIB, max_project_bytes=8*admission.GIB)
    usage = SimpleNamespace(free=45*admission.GIB)
    monkeypatch.setattr(admission.shutil, "disk_usage", lambda _path: usage)
    monkeypatch.setattr(admission, "saturated", lambda resource, limit: False)
    monkeypatch.setattr(admission, "memory_available", lambda: admission.RAM_FLOOR)
    assert admission.can_start(settings, 7)
    budget = admission.ImportBudget()
    with budget.reserve(settings), budget.reserve(settings), budget.reserve(settings):
        with pytest.raises(HTTPException) as error, budget.reserve(settings, timeout=0):
            pytest.fail()
        assert error.value.status_code == 503
    assert budget.reserved == 0
    monkeypatch.setattr(admission, "saturated", lambda resource, limit: resource == "cpu")
    assert not admission.can_start(settings, 1)
    usage.free = 1
    assert not admission.can_start(settings, 0)


def test_explicit_pool_requires_exact_volume_and_never_creates_a_fallback(monkeypatch):
    root = Path("/state/preparation")
    digest = hashlib.sha256(str(root).encode()).hexdigest()
    uuid = str(uuid4())
    monkeypatch.setenv("EDITOR_TASKFS_POOL_UUID", uuid)
    monkeypatch.setattr(controller, "docker", lambda *args: pytest.fail("unexpected mutation"))
    options = dict(type="ext4", device="/dev/disk/by-uuid/"+uuid, o="rw,nosuid,nodev,noatime")
    item = dict(Name="zoj-taskfs-pool-"+digest[:24], Driver="local", Labels={"zoj.taskfs.pool":digest},
                Options=options)
    manifest = (Path(__file__).parents[1]/"deploy/compose.preparation.disk.yaml").read_text()
    assert item["Name"] in manifest and digest in manifest
    monkeypatch.setattr(controller, "inspect", lambda kind, name: item)
    controller.check_pool(root)
    for item in (dict(item, Options=None), dict(item, Options=dict(options, device="/dev/sda")), None):
        with pytest.raises(controller.DockerTaskFSError):
            controller.check_pool(root)


def test_engine_error_never_includes_raw_stderr(monkeypatch):
    response = SimpleNamespace(returncode=125, stderr="no space left on device /private/value")
    monkeypatch.setattr(controller.subprocess, "run", lambda *args, **kwargs: response)
    with pytest.raises(controller.DockerTaskFSError, match="no space left") as failure:
        controller.docker("run", "-d", "secret")
    assert "private" not in str(failure.value) and "secret" not in str(failure.value)


@pytest.mark.parametrize("interactive", [False, True])
def test_case_files_released_before_job_finishes(tmp_path, monkeypatch, interactive):
    from app.sandbox import Sandbox, Program, CATALOG_DIGEST, runtime_profile_id
    sandbox = Sandbox.__new__(Sandbox)
    sandbox.root = tmp_path
    artifacts = tmp_path / "compiled"
    artifacts.mkdir()
    (artifacts / "main").write_bytes(b"program")
    program = Program("main", "cpp17", artifacts, ["./main"], runtime_profile_id("cpp17"), CATALOG_DIGEST)
    folders = []

    def execute(folder, *args, **kwargs):
        assert folder.is_dir()
        folders.append(folder)
        if len(folders) == 2:
            raise RuntimeError("cancel")
        return {"output": b"result"}

    monkeypatch.setattr(sandbox, "execute", execute)
    def invoke():
        if interactive:
            return sandbox.interactive(program, program, b"input")
        return sandbox.run(program, files={"test.in": b"input"})

    assert invoke()["output"] == b"result"
    assert not folders[0].exists()
    with pytest.raises(RuntimeError, match="cancel"):
        invoke()
    assert not folders[1].exists()
    assert (artifacts / "main").read_bytes() == b"program"


def test_shared_workspace_charges_only_unallocated_capacity(monkeypatch, tmp_path):
    slots = admission.WorkspaceSlots(tmp_path, 48)
    available = SimpleNamespace(free=348 * admission.GIB)
    monkeypatch.setattr(admission.shutil, "disk_usage", lambda root: available)
    assert slots.available() == 48
    available.free -= 20 * admission.GIB
    assert slots.available() == 45
    available.free = admission.DISK_FLOOR + slots.charge
    assert slots.acquire(timeout=0)
    assert not slots.acquire(timeout=0)
    image = tmp_path / ".taskfs" / "task-example" / "backing.ext4"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"data")
    available.free -= image.stat().st_blocks * 512
    assert slots.available() == 1
    slots.release()
    assert not slots.acquire(timeout=0)
    available.free = 2 * admission.DISK_FLOOR
    assert slots.acquire(timeout=0)
    slots.release()


def test_workspace_handoff_rejects_stale_or_extra_files(tmp_path):
    import runpy
    import shutil
    verify = runpy.run_path(str(Path(__file__).parents[1] / "deploy/verify-workspace.py"))["verify"]
    source, copy = tmp_path / "source", tmp_path / "copy"
    source.mkdir()
    copy.mkdir()
    (copy / ".workspace-uuid").write_text("volume")
    (source / "blob").write_text("v1")
    shutil.copy2(source / "blob", copy / "blob")
    (source / "work").mkdir()
    (source / "work/temporary").touch()
    verify(source, copy)
    (copy / "stale").touch()
    with pytest.raises(FileNotFoundError):
        verify(source, copy)
    (copy / "stale").unlink()
    (source / "blob").write_text("changed")
    with pytest.raises(ValueError):
        verify(source, copy)
