from types import SimpleNamespace
import json
import threading
import time

from pydantic import SecretStr
import pytest

from app import admin_preparation, preparation_monitor as mod
from app.config import get_settings
from app.db import Job, Problem, SessionLocal


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    root = tmp_path / "tools"
    root.mkdir()
    path = tmp_path / "status.json"
    monkeypatch.setattr(mod, "STATUS", path)
    monkeypatch.setattr(mod.preparation_rpc, "request", lambda check: "0" * 64)
    settings = SimpleNamespace(work_dir=root, preparation_slots=4, preparation_build_slots=1)
    return mod.Monitor(settings, threading.BoundedSemaphore(4), path)


def test_cleanup_waits_for_idle_and_positive_rpc(monitor, monkeypatch):
    with monitor.track("validator") as task, monitor.held(task):
        mod.workspace_cleanup.block(monitor.root)
        assert monitor.check(1) == "draining"
        assert monitor.check(10) == "draining"
        with pytest.raises(mod.workspace_cleanup.RecoveryBlocked):
            with monitor.track("compile"):
                pytest.fail()
    assert monitor.check(11) == "draining"
    assert monitor.check(16) == "draining"
    def fail(check):
        raise OSError()
    monkeypatch.setattr(mod.preparation_rpc, "request", fail)
    assert monitor.check(17) == "unreachable"
    assert monitor.incident["attempts"] == 1
    assert monitor.incident["end"] is None
    monkeypatch.setattr(mod.preparation_rpc, "request", lambda check: "0" * 64)
    assert monitor.check(20) == "healthy"
    assert monitor.events == [{"start": 1, "end": 20, "cause": "cleanup", "attempts": 1}]


def test_ambiguous_ownership_is_not_cleaned(monitor):
    mod.workspace_cleanup.block(monitor.root)
    unowned = monitor.root / "legacy"
    unowned.mkdir()
    assert monitor.check(100) == "draining"
    assert monitor.check(108) == "blocked"
    assert unowned.exists() and monitor.incident["attempts"] == 0
    with pytest.raises(mod.workspace_cleanup.RecoveryBlocked):
        mod.workspace_cleanup.require_ready(monitor.root)


def test_recovery_tries_are_bounded(monitor, monkeypatch):
    mod.workspace_cleanup.block(monitor.root)
    monkeypatch.setattr(mod.workspace_cleanup, "recover", lambda root: {"failed": 1})
    assert monitor.check(0) == "draining"
    for at in (7, 10, 40, 75, 120):
        assert monitor.check(at) == "blocked"
    assert monitor.incident["attempts"] == 3


def test_live_slots_and_stale_data(monitor):
    with monitor.track("compile") as one, monitor.track("validator"):
        with monitor.held(one, build=True), monitor.held(one):
            monitor.stage(one, "running")
            monitor.publish()
            now = int(time.time())
            info = admin_preparation.health(now)
            assert info["state"] == "healthy"
            assert info["building"] == info["waiting"] == 1
            assert info["active"][0]["slot"] == 1
            assert info["active"][0]["stage"] == "running"
            stale = admin_preparation.health(now + 60)
            assert stale["state"] == "stale" and "active" not in stale
    monitor.publish()
    assert admin_preparation.health(now)["active"] == []
    assert monitor.free == {1, 2, 3, 4}
    monitor.path.write_text("{}")
    assert admin_preparation.health(now)["state"] == "unknown"


def test_controller_history_survives_restart(monitor):
    monitor.open("rpc", int(time.time()) - 12)
    monitor.publish()
    restored = mod.Monitor(SimpleNamespace(work_dir=monitor.root, preparation_slots=4,
                                         preparation_build_slots=1), monitor.slots, monitor.path)
    assert restored.events == monitor.events and restored.events[0]["end"]


def test_admin_endpoint_requires_bridge_and_limits_fields(client, problem, monitor, monkeypatch):
    token = "test-only-private-admin-bridge-key-1234"
    monkeypatch.setattr(get_settings(), "core_admin_token", SecretStr(token))
    headers = {"Authorization": "Bearer " + token}
    url = "/api/internal/core-admin/preparation"
    assert client.get(url).status_code == 401
    with SessionLocal.begin() as db:
        owner = db.get(Problem, problem).owner_id
        for status in ("running", "queued", "completed"):
            db.add(Job(problem_id=problem, user_id=owner, kind="verify", status=status,
                       document={"code": "not-for-display"}, document_hash="0"*64,
                       workspace_version=1, revision=0,
                       result={"progress": 40, "logs": "not-for-display",
                               "verification_progress": {"current": 2, "total": 5, "phase": "preparing"}}))
    monitor.publish()
    response = client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store" and "not-for-display" not in response.text
    result = response.json()
    assert result["running"]["count"] == result["queued"]["count"] == 1
    assert result["running"]["items"][0]["current"] == 2
    assert result["controller"]["state"] == "healthy"
    compact = client.get(url + "?compact=true", headers=headers).json()
    assert "running" not in compact and "active" not in compact["controller"]
