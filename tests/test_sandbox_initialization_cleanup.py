import pytest

from app import agent_transport
from app.config import get_settings
from app.sandbox import Sandbox, SandboxError


def test_missing_agent_context_creates_no_workspace(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "work_dir", tmp_path / "work")
    monkeypatch.setattr(settings, "execution_transport", "agent")
    with pytest.raises(SandboxError, match="문맥"):
        Sandbox(remote_context=None)
    assert not settings.work_dir.exists() or not list(settings.work_dir.iterdir())


def test_transport_constructor_failure_removes_partial_workspace(tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "work_dir", tmp_path / "work")
    monkeypatch.setattr(settings, "execution_transport", "agent")
    def fail(sandbox, _):
        (sandbox.root / "partial.task.zip").write_bytes(b"synthetic partial archive")
        raise OSError("Synthetic transport initialization failure")
    monkeypatch.setattr(agent_transport, "AgentTransport", fail)
    with pytest.raises(OSError, match="Synthetic"):
        Sandbox(remote_context={"user": "synthetic"})
    assert not list(settings.work_dir.glob("editor-*"))
