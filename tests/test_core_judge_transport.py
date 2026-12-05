from app.judge_catalog import CATALOG_ID, CATALOG_DIGEST
from contextlib import contextmanager
from json import loads
import ssl
import threading
from types import SimpleNamespace
from zipfile import ZipFile

import certifi
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import core_judge, judge_bridge
from app.config import Settings
from app.db import SessionLocal, User
from app.pipeline import Pipeline
from test_judge_bridge import fixture_data, record


@pytest.mark.parametrize("ca_file", ["", certifi.where()])
def test_core_judge_sets_only_its_own_tls_trust(monkeypatch, ca_file):
    settings = Settings(
        _env_file=None,
        auth_mode="local",
        core_judge_api_url="https://core.test/api",
        core_judge_token="editor-test-token-not-a-live-credential",
        core_judge_ca_file=ca_file,
    )
    monkeypatch.setattr(core_judge, "get_settings", lambda: settings)
    calls = {}

    def request(method, url, **options):
        calls["request"] = (method, url, options)
        return httpx.Response(200, json={"data": {"online_nodes": 1}})

    @contextmanager
    def client(**options):
        calls["client"] = options
        yield SimpleNamespace(request=request)

    monkeypatch.setattr(core_judge.httpx, "Client", client)
    assert core_judge.request("GET", "/capabilities") == {"online_nodes": 1}
    assert calls["request"][:2] == ("GET", "https://core.test/api/judge/v1/editor/capabilities")
    assert calls["client"]["trust_env"] is False
    verify = calls["client"]["verify"]
    if ca_file:
        assert isinstance(verify, ssl.SSLContext)
        assert verify.verify_mode == ssl.CERT_REQUIRED
        assert verify.check_hostname is True
        assert verify.get_ca_certs()
    else:
        assert settings.core_judge_ca_file is None
        assert verify is True


def test_core_judge_ca_requires_the_matching_transport(monkeypatch):
    monkeypatch.delenv("EDITOR_CORE_JUDGE_API_URL", raising=False)
    monkeypatch.delenv("EDITOR_CORE_JUDGE_TOKEN", raising=False)
    with pytest.raises(ValidationError, match="Set EDITOR_CORE_JUDGE_API_URL ending in /api"):
        Settings(_env_file=None, auth_mode="local", core_judge_ca_file="/certs/core.crt")


def test_missing_core_ca_returns_a_sanitized_transport_error(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        auth_mode="local",
        core_judge_api_url="https://core.test/api",
        core_judge_token="editor-test-token-not-a-live-credential",
        core_judge_ca_file=tmp_path / "missing.crt",
    )
    monkeypatch.setattr(core_judge, "get_settings", lambda: settings)
    with pytest.raises(HTTPException) as error:
        core_judge.request("GET", "/capabilities")
    assert error.value.status_code == 503
    assert error.value.detail == {"message": "공용 채점기에 연결할 수 없습니다."}


def test_common_capabilities_keep_editor_admission_contract(monkeypatch):
    monkeypatch.setattr(core_judge, "enabled", lambda: True)
    monkeypatch.setattr(core_judge, "request", lambda *_a, **_kw: {
        "catalog_id":CATALOG_ID, "catalog_digest":CATALOG_DIGEST, "protocol": "editor-execute-v1", "online_nodes": 2, "runtime_revision": "core-test",
        "reference_output_online_nodes": 1, "subtask_online_nodes": 1,
    })
    def unexpected(*_a, **_kw):
        raise AssertionError("Contest API used in Core Judge mode")
    monkeypatch.setattr(judge_bridge, "remote", unexpected)
    value = judge_bridge.capabilities(None)
    assert value["execution"] == {"catalog_id":CATALOG_ID, "catalog_digest":CATALOG_DIGEST, "protocol": "editor-execute-v1", "online_nodes": 2,
                                  "runtime_revision": "core-test", "reference_output_online_nodes": 1, "subtask_online_nodes": 1}
    assert value["reference_output_protocol"] == "editor-reference-output-v1"


def test_common_snapshots_keep_verdict_and_reference_bytes(monkeypatch, tmp_path):
    path = tmp_path / "operation.judge.zip"
    path.write_bytes(b"synthetic snapshot")
    monkeypatch.setattr(core_judge, "get_settings", lambda: SimpleNamespace(runtime_revision="fallback"))
    replies = iter([
        {"id": "operation", "status": "completed", "result_available": True},
        {"id": "operation", "status": "completed", "result_available": True, "execution_revision": "core-test"},
        {"result": {"final_status": "accepted", "testcase_results": [{"index": 1, "final_status": "accepted", "output_base64": "eAo="}]}},
    ])
    calls = []
    def request(method, address, **kwargs):
        calls.append((method, address, kwargs))
        return next(replies)
    monkeypatch.setattr(core_judge, "request", request)
    result = core_judge.snapshot_submit(path)
    assert calls[0] == ("POST", "/snapshots/operation", {"package": path, "actor_account_id": None})
    assert calls[-1][:2] == ("GET", "/jobs/operation/result")
    assert result["status"] == "accepted" and result["runtime_revision"] == "core-test"
    assert result["result"]["testcase_results"][0]["output_size"] == 2


@pytest.mark.parametrize("account_id", [None, "0915bde0-302b-4a47-b8f5-b9aa3c2eee38"])
def test_editor_job_requester_is_private_core_submission_metadata(problem, monkeypatch, tmp_path, account_id):
    settings = Settings(
        _env_file=None,
        auth_mode="local",
        core_judge_api_url="https://core.test/api",
        core_judge_token="editor-test-token-not-a-live-credential",
    )
    monkeypatch.setattr(core_judge, "get_settings", lambda: settings)
    fixture = fixture_data(problem, tmp_path)
    with SessionLocal() as db:
        requester = User(
            email="requester@example.test", handle="requester",
            display_name="Job requester", central_account_id=account_id,
        )
        db.add(requester)
        db.flush()
        assert fixture.job.user_id != requester.id
        fixture.job.user_id = requester.id
        db.commit()
    fixture.job.document = fixture.doc
    fixture.job.options.update(execution_transport="agent", execution_backend="zoj",
                               reference_output_protocol="editor-reference-output-v1")
    calls = []

    def request(method, url, *, headers, content=None, json=None):
        path = httpx.URL(url).path.removeprefix("/api/judge/v1/editor")
        assert headers["Authorization"] == "Bearer " + settings.core_judge_token.get_secret_value()
        calls.append((method, path, headers.get("X-ZOJ-Actor-Account-Id")))
        if content is not None:
            with ZipFile(content) as zip_file:
                manifest = loads(zip_file.read("manifest.json"))
            assert "actor_account_id" not in manifest and "requester@example.test" not in repr(manifest)
        if path.startswith("/artifacts/"):
            return httpx.Response(204)
        if path == "/jobs":
            assert set(json) == {"id", "assignment", "required_capabilities", "queue"}
            assert set(json["assignment"]["submission"]) == {"submission_id", "submission_kind"}
            return httpx.Response(200, json={"data": {
                "id": json["id"], "status": "completed",
                "result": {"status": "ok", "exit_code": 0, "cpu_ms": 17, "wall_ms": 21,
                           "memory_kb": 5000, "stderr": "", "output_base64": "Mwo=", "artifacts": {}},
            }})
        assert path.startswith("/snapshots/")
        verdict = record(run_id=path.rsplit("/", 1)[-1])
        verdict.update(status="completed", execution_revision="core-test")
        return httpx.Response(200, json={"data": verdict})

    @contextmanager
    def client(**_options):
        yield SimpleNamespace(request=request)

    monkeypatch.setattr(core_judge.httpx, "Client", client)
    pipeline = Pipeline(fixture.job, lambda _: None, lambda: None)
    try:
        folder = pipeline.sandbox.new_folder()
        (folder / "sum.py").write_text("print(3)")
        assert pipeline.sandbox.execute(folder, ["python3", "sum.py"])["output"] == b"3\n"
        runs = judge_bridge.run_batch(
            pipeline, SimpleNamespace(email="different-user@example.test"), "main.cpp", "tests",
            fixture.result["testsets"]["tests"], 0, threading.Event(),
        )
        assert runs["status"] == "accepted"
        assert calls == [
            ("PUT", calls[0][1], None),
            ("POST", "/jobs", account_id),
            ("POST", "/snapshots/" + runs["id"], account_id),
        ]
        assert calls[0][1].startswith("/artifacts/")
    finally:
        pipeline.sandbox.close()
