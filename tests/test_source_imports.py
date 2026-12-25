import hashlib
import io
import json
import zipfile
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app import source_imports, zoj_problems
from app.config import get_settings
from app.db import ImportSource, Problem, SessionLocal
from test_zoj import saved_package

API = "/api/imports/source"
BOOK = {"kind": "problems", "token": "a"*64}


def serve(monkeypatch, data, kind="published", status=200):
    settings = get_settings()
    monkeypatch.setattr(settings, "zoj_api_url", "https://contest.example.com/api")
    monkeypatch.setattr(settings, "problems_api_url", "https://problems.example.com/api")
    monkeypatch.setattr(settings, "zoj_bridge_secret", SecretStr("c"*40))
    monkeypatch.setattr(settings, "problems_bridge_secret", SecretStr("p"*40))
    def handler(request):
        assert request.headers["X-Editor-Signature"]
        assert request.headers["X-Editor-Content-Sha256"] == hashlib.sha256(request.read()).hexdigest()
        if kind == "contest":
            assert request.method == "GET" and request.url.path.endswith("/archive")
        else:
            assert request.method == "POST" and request.content == BOOK["token"].encode()
        return httpx.Response(status, headers={"content-type":"application/zip", "X-ZOJ-Source":kind,
                               "X-ZOJ-Revision":"3", "X-ZOJ-Reference":"612"}, content=data)
    transport = httpx.MockTransport(handler)
    factory = httpx.Client
    monkeypatch.setattr(source_imports, "httpx", type("MockHTTP", (), {
        "Client": lambda **kw: factory(transport=transport),
        "Timeout": httpx.Timeout, "HTTPError": httpx.HTTPError,
    }))


def test_import_keeps_draft_and_pins_published_target(owner, problem, monkeypatch):
    _, path = saved_package(problem, owner)
    serve(monkeypatch, path.read_bytes())
    result = owner.post(API, json=BOOK)
    assert result.status_code == 200, result.text
    key = result.json()["id"]
    assert key != problem
    assert owner.get(f"/api/problems/{key}").json()["import_source"]["revision"] == 3
    assert owner.post(API, json=BOOK).json()["id"] == key
    with SessionLocal() as db:
        assert db.get(ImportSource, key).reference == "612"
    endpoint = f"/api/problems/{key}/zoj-problems-publications"
    job, _ = saved_package(key, owner)
    assert owner.post(endpoint, json={"job_id": job}).status_code == 409
    assert owner.post(endpoint, json={"job_id": job,"target_problem_id":612,"expected_revision":4}).status_code == 409
    monkeypatch.setattr(zoj_problems, "remote", lambda method, path, *a, **kw: {"path":path})
    result = owner.post(endpoint, json={"job_id":job,"target_problem_id":612,"expected_revision":3})
    assert "target_problem_id=612&expected_revision=3" in result.json()["path"]


@pytest.mark.parametrize("with_snapshot", [False, True])
def test_contest_uses_live_statement_and_tests(owner, problem, monkeypatch, with_snapshot):
    _, path = saved_package(problem, owner)
    out = io.BytesIO()
    with zipfile.ZipFile(path) as archive, zipfile.ZipFile(out, "w") as new:
        manifest = json.loads(archive.read("manifest.json"))
        manifest["problem"].update(title="대회 수정본", statement="새 지문")
        import copy
        previous = copy.deepcopy(manifest["testcase_sets"][0])
        previous.update(version=1, is_active=False)
        manifest["testcase_sets"][0]["version"] = 2
        case = manifest["testcase_sets"][0]["testcases"][0]
        manifest["testcase_sets"].insert(0, previous)
        case["input"] = "changed.in"
        changed = b"97 230\n"
        sha = hashlib.sha256(changed).hexdigest()
        manifest["files"].append({"path":"changed.in","size":len(changed),"sha256":sha})
        new.writestr("changed.in", changed)
        if not with_snapshot:
            manifest["assets"] = [a for a in manifest["assets"] if a["original_filename"] != "editor-project.json"]
        for name in archive.namelist():
            if name != "manifest.json":
                new.writestr(name, archive.read(name))
        new.writestr("manifest.json", json.dumps(manifest))
    serve(monkeypatch, out.getvalue(), "contest")
    payload = {"kind":"contest","contest_id":str(uuid4()),"problem_id":str(uuid4())}
    result = owner.post(API, json=payload)
    assert result.status_code == 200, result.text
    with SessionLocal() as db:
        doc = db.get(Problem, result.json()["id"]).document
        assert doc["info"]["name"] == "대회 수정본"
        assert doc["statements"]["korean"]["legend"] == "새 지문"
        assert next(iter(doc["testsets"])) == "tests"
        assert doc["testsets"]["tests"]["tests"]["1"]["input_sha"] == sha
        assert doc["testsets"]["tests_v1"]["tests"]["1"]["input_sha"] != sha


def test_review_is_an_isolated_copy_and_not_a_publish_source(owner, problem, monkeypatch):
    _, path = saved_package(problem, owner)
    serve(monkeypatch, path.read_bytes(), "review")
    key = owner.post(API, json=BOOK).json()["id"]
    assert key != problem
    job, _ = saved_package(key, owner)
    endpoint = f"/api/problems/{key}/zoj-problems-publications"
    assert owner.get(endpoint).json()["review_only"]
    assert owner.post(endpoint, json={"job_id":job}).status_code == 403


@pytest.mark.parametrize("status", [403, 302, 409, 200])
def test_invalid_source_never_creates_workspaces(owner, monkeypatch, status):
    serve(monkeypatch, b"bad zip", status=status)
    assert owner.post(API, json=BOOK).status_code >= 400
    with SessionLocal() as db:
        assert not db.scalar(select(Problem))
