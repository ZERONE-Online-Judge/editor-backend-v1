import hashlib
import hmac
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app import zoj
from app import zoj_problems
from app.config import get_settings
from app.db import ImportSource, Job, Publication, SessionLocal
from app.file_limits import MAX_ZOJ_ARCHIVE_BYTES
from test_zoj import saved_package


def production_bridge(**changes):
    from app.config import Settings
    values = dict(
        env="production", execution_transport="agent", zoj_api_url="https://contest.zoj.kr/api",
        zoj_bridge_secret="contest-bridge-fixture-secret-long-enough", public_origin="https://editor.zoj.kr",
        database_url="postgresql+psycopg://unused", session_secret="s" * 32,
        auth_mode="zoj", auth_api_url="https://contest.zoj.kr/api", auth_bridge_secret="auth-fixture-secret-long-enough-32",
        problems_api_url="http://192.0.2.138:8073/api", problems_bridge_secret="problems-bridge-fixture-distinct-secret",
        problems_allow_private_http=True, problems_http_cidr="192.0.2.0/24",
    )
    return Settings(**(values | changes))


def test_problems_private_http_requires_explicit_scope_and_opt_in():
    for cidr in ("", "0.0.0.0/0", "192.0.2.0/23", "192.0.2.7/32", "8.8.8.0/24", "127.0.0.0/24"):
        with pytest.raises(ValueError):
            production_bridge(problems_http_cidr=cidr)
    assert production_bridge().problems_api_url == "http://192.0.2.138:8073/api"
    for url in ("http://problems.zoj.kr/api", "http://198.51.100.138:8073/api", "http://127.0.0.1:8073/api", "http://169.254.169.254/api"):
        with pytest.raises(ValueError):
            production_bridge(problems_api_url=url)
    with pytest.raises(ValueError):
        production_bridge(problems_allow_private_http=False)
    assert production_bridge(problems_api_url="https://problems-api.zoj.kr/api", problems_allow_private_http=False)


def test_problems_bridge_rejects_missing_or_reused_service_keys():
    for changes in (
        {"problems_bridge_secret": None},
        {"problems_api_url": ""},
        {"problems_bridge_secret": "contest-bridge-fixture-secret-long-enough"},
        {"problems_api_url": "https://user:pass@problems.zoj.kr/api"},
        {"problems_api_url": "https://problems.zoj.kr/api?redirect=bad"},
    ):
        with pytest.raises(ValueError):
            production_bridge(**changes)


@pytest.mark.parametrize("size", [512 * 1024**2 + 1, MAX_ZOJ_ARCHIVE_BYTES - 1, MAX_ZOJ_ARCHIVE_BYTES])
def test_problems_publication_accepts_verified_packages_through_editor_limit(owner, problem, monkeypatch, size):
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    path = SimpleNamespace(stat=lambda: SimpleNamespace(st_size=size))
    monkeypatch.setattr(zoj_problems, "verified_package", lambda *args: (SimpleNamespace(revision=0), path, "digest"))
    transferred = []
    monkeypatch.setattr(zoj_problems, "remote", lambda *args, **kwargs: transferred.append(args) or {"status": "pending"})
    endpoint = f"/api/problems/{problem}/zoj-problems-publications"
    assert owner.post(endpoint, json={"job_id": "a" * 32}).status_code == 200
    assert len(transferred) == 1


def test_problems_publication_rejects_above_editor_archive_limit_before_transfer(owner, problem, monkeypatch):
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    path = SimpleNamespace(stat=lambda: SimpleNamespace(st_size=MAX_ZOJ_ARCHIVE_BYTES + 1))
    monkeypatch.setattr(zoj_problems, "verified_package", lambda *args: (SimpleNamespace(revision=0), path, "digest"))
    transferred = []
    monkeypatch.setattr(zoj_problems, "remote", lambda *args, **kwargs: transferred.append(args) or {"status": "pending"})
    response = owner.post(f"/api/problems/{problem}/zoj-problems-publications", json={"job_id": "a" * 32})
    assert response.status_code == 413 and response.json()["error"]["code"] == "problems_package_too_large"
    assert "2GiB" in response.json()["error"]["message"] and not transferred


def test_editor_requests_review_with_signed_verified_zip(owner, problem, monkeypatch):
    job_id, path = saved_package(problem, owner)
    package = path.read_bytes()
    secret = "independent-problems-service-test-secret"
    settings = get_settings()
    monkeypatch.setattr(settings, "problems_api_url", "https://problems-api.example.test/api")
    monkeypatch.setattr(settings, "problems_bridge_secret", SecretStr(secret))
    publication = {"id": "request", "title": "두 수의 합", "status": "pending", "source_revision": 0,
        "created_at": "2026-11-29T02:00:00Z"}
    methods = []

    def receive(request):
        methods.append(request.method)
        assert request.url.host == "problems-api.example.test"
        target = request.url.raw_path.decode()
        assert target == request.url.path + "?source_problem_id=" + problem + (
            "&source_revision=0" if request.method == "POST" else "")
        body = request.read()
        assert body == (package if request.method == "POST" else b"")
        digest = hashlib.sha256(body).hexdigest()
        headers = request.headers
        assert headers["x-editor-content-sha256"] == digest
        identity = headers["x-editor-identity"]
        assert identity == "YXV0aG9yQGV4YW1wbGUuY29t"
        canonical = "\n".join(["zoj-editor-problems-v1", request.method, target, headers["x-editor-timestamp"],
            headers["x-editor-nonce"], identity, digest])
        assert headers["x-editor-signature"] == hmac.new(secret.encode(), canonical.encode(), "sha256").hexdigest()
        if request.url.path == "/api/editor/problems/publication-updates":
            assert request.method == "GET"
            return httpx.Response(200, json={"data": {"requests": [], "targets": []}})
        assert request.url.path == "/api/editor/problems/publication-requests"
        return httpx.Response(200, json={"data": publication if request.method == "POST" else {"requests": [publication]}})

    client = httpx.Client
    monkeypatch.setattr(zoj.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(receive), **kwargs))
    endpoint = f"/api/problems/{problem}/zoj-problems-publications"
    response = owner.post(endpoint, json={"job_id": job_id})
    assert response.status_code == 200, response.text
    assert response.json() == publication
    assert owner.get(endpoint).json() == {"configured": True, "public_origin": "https://problems.zoj.kr", "requests": [publication], "targets": []}
    assert methods == ["POST", "GET", "GET"]


def test_publication_source_uses_the_signed_account_and_verified_contest_history(owner, problem, monkeypatch):
    job_id, _ = saved_package(problem, owner)
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        for i, result in enumerate([{"problem_id": "ok"}, {}]):
            db.add(Publication(operation_id=str(i), problem_id=problem, user_id=job.user_id, job_id=job_id,
                               contest_id=f"contest-{i}", division_id="main", problem_code="A", result=result, created_at=i))
        db.commit()
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    sent = []

    def capture(method, path, *args, **kwargs):
        if method == "GET":
            return {"requests": [], "targets": [], "author_handle": "writer"}
        sent.append(parse_qs(urlsplit(path).query))
        return {"status": "pending"}

    monkeypatch.setattr(zoj_problems, "remote", capture)
    endpoint = f"/api/problems/{problem}/zoj-problems-publications"
    info = owner.get(endpoint).json()
    assert info["author_handle"] == "writer" and info["last_contest_id"] == "contest-0"
    for invalid in ({"author_handle": "other"}, {"contest_title": " "}, {"contest_title": "a\nb"},
                    {"contest_title": "대회", "target_problem_id": 80, "expected_revision": 1}):
        assert owner.post(endpoint, json={"job_id": job_id, **invalid}).status_code == 422
    assert owner.post(endpoint, json={"job_id": job_id, "contest_title": "  한글  & C++ 대회 "}).status_code == 200
    assert sent == [{"source_problem_id": [problem], "source_revision": ["0"], "contest_title": ["한글 & C++ 대회"]}]
    contest_id = "12345678-1234-1234-1234-1234567890ab"
    for data in ({"contest_id": contest_id, "contest_title": "wrong"},
                 {"source_url": "javascript:void(0)", "contest_title": "cup"}, {"source_url": "https://example.org"}):
        assert owner.post(endpoint, json={"job_id": job_id, **data}).status_code == 422
    monkeypatch.setattr(zoj_problems, "contests", lambda user: {"contests": []})
    assert owner.post(endpoint, json={"job_id": job_id, "contest_id": contest_id}).status_code == 403
    monkeypatch.setattr(zoj_problems, "contests", lambda user: {"contests": [{"id": contest_id, "title": "HEPC"}]})
    assert owner.post(endpoint, json={"job_id": job_id, "contest_id": contest_id}).status_code == 200
    assert sent[-1]["contest_id"] == [contest_id] and sent[-1]["contest_title"] == ["HEPC"]
    for flag in (True, False):
        assert owner.post(endpoint, json={"job_id": job_id, "contest_id": contest_id,
                                          "credit_author": flag}).status_code == 200
        assert sent[-1]["contest_id"] == [contest_id]
        assert sent[-1]["credit_author"] == [str(flag).lower()]
    for invalid in ({"credit_author": "true"}, {"credit_author": False},
                    {"author_handles": ["writer", "writer"]}, {"reviewer_handles": ["a@b.com"]},
                    {"reviewer_handles": ["tester"], "target_problem_id": 80, "expected_revision": 1},
                    {"credit_author": True, "target_problem_id": 80, "expected_revision": 1}):
        assert owner.post(endpoint, json={"job_id": job_id, **invalid}).status_code == 422
    assert owner.post(endpoint, json={"job_id": job_id, "contest_id": contest_id, "credit_author": False,
                                      "author_handles": ["alice", "bob"], "reviewer_handles": ["bob", "chris"]}).status_code == 200
    assert sent[-1]["author_handles"] == ["alice,bob"] and sent[-1]["reviewer_handles"] == ["bob,chris"]
    url = "https://example.org/?id=1&title=a"
    assert owner.post(endpoint, json={"job_id": job_id, "contest_title": "Cup", "source_url": url}).status_code == 200
    assert sent[-1]["source_url"] == [url]
    with SessionLocal() as db:
        db.add(ImportSource(problem_id=problem, kind="contest", reference=contest_id + "/problem", revision=0))
        db.commit()
    assert owner.post(endpoint, json={"job_id": job_id, "contest_title": "Other"}).status_code == 409
    assert owner.post(endpoint, json={"job_id": job_id}).status_code == 200
    assert sent[-1]["contest_id"] == [contest_id]


def test_signed_source_reuse_and_hosted_division_validation(owner, problem, monkeypatch):
    job_id, _ = saved_package(problem, owner)
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    contest = "12345678-1234-1234-1234-1234567890ab"
    division = "12345678-1234-1234-1234-1234567890cd"
    monkeypatch.setattr(zoj_problems, "contests", lambda _: {"contests": [
        {"id": contest, "title": "2027 HEPC", "divisions": [{"id": division, "name": "COSS"}]}
    ]})
    sent = []

    def capture(method, path, *args, **kwargs):
        assert kwargs["purpose"] == zoj_problems.PROBLEMS_BRIDGE_PURPOSE
        sent.append(parse_qs(urlsplit(path).query))
        return {"sources": [{"id": 7}], "private": "omit"} if method == "GET" else {"status": "pending"}

    monkeypatch.setattr(zoj_problems, "remote", capture)
    root = f"/api/problems/{problem}/zoj-problems-"
    assert owner.get(root + "sources?q=Cup").json() == {"sources": [{"id": 7}]}
    assert sent[-1]["source_query"] == ["Cup"]
    endpoint = root + "publications"
    hosted = {"job_id": job_id, "contest_id": contest}
    entry = {"division_id": division, "division": "wrong", "stage": "본선", "code": "A"}
    assert owner.post(endpoint, json={**hosted, "source_path": {"entries": [entry]}}).status_code == 200
    assert json.loads(sent[-1]["source_path"][0])["entries"] == [{**entry, "division": "COSS"}]
    for invalid in ({"entries": [{"division_id": contest}]}, {"source_id": 7}, {"year": 2100},
                    {"entries": [entry, entry]}, {"entries": [{"division": "unverified"}]}):
        assert owner.post(endpoint, json={**hosted, "source_path": invalid}).status_code == 422
    assert len(sent) == 2
    external = {"job_id": job_id, "credit_author": False, "source_path": {"source_id": 7}}
    assert owner.post(endpoint, json=external).status_code == 200
    assert json.loads(sent[-1]["source_path"][0]) == {"source_id": 7}


def test_contributor_lookup_only_returns_handles(owner, problem, monkeypatch):
    from app import zoj_problems
    def lookup(method, path, user, **kwargs):
        assert method == "GET"
        assert path == f"{zoj_problems.bridge_path}?source_problem_id={problem}&contributor_prefix=te"
        assert kwargs["purpose"] == zoj_problems.PROBLEMS_BRIDGE_PURPOSE
        return {"handles": ["test", "testing"], "private": "omitted"}
    monkeypatch.setattr(zoj_problems, "remote", lookup)
    route = f"/api/problems/{problem}/zoj-problems-contributors"
    assert owner.get(route, params={"prefix": "te"}).json() == {"handles": ["test", "testing"]}
    for prefix in ("", "a", "a@example.org", "%_"):
        assert owner.get(route, params={"prefix": prefix}).status_code == 422


@pytest.mark.parametrize("target", [17, "17"])
def test_editor_sends_an_explicit_versioned_update_with_the_verified_zip(owner, problem, monkeypatch, target):
    job_id, path = saved_package(problem, owner)
    with SessionLocal() as db:
        db.add(ImportSource(problem_id=problem, kind="published", reference="17", revision=3))
        db.commit()
    settings = get_settings()
    secret = "problems-update-fixture-distinct-service-secret"
    monkeypatch.setattr(settings, "problems_api_url", "https://problems-api.example.test/api")
    monkeypatch.setattr(settings, "problems_bridge_secret", SecretStr(secret))
    seen = []

    def receive(request):
        seen.append(request)
        assert request.url.raw_path.decode() == ("/api/editor/problems/publication-updates?source_problem_id=" + problem
            + "&source_revision=0&target_problem_id=17&expected_revision=3&base_kind=published")
        assert request.read() == path.read_bytes()
        assert request.extensions["timeout"]["read"] == 300 and request.extensions["timeout"]["connect"] == 5
        digest = hashlib.sha256(request.content).hexdigest()
        canonical = "\n".join(["zoj-editor-problems-v1", "POST", request.url.raw_path.decode(),
            request.headers["x-editor-timestamp"], request.headers["x-editor-nonce"], request.headers["x-editor-identity"], digest])
        assert request.headers["x-editor-signature"] == hmac.new(secret.encode(), canonical.encode(), "sha256").hexdigest()
        return httpx.Response(202, json={"data": {"id": "update-request", "status": "pending", "request_kind": "update"}})

    client = httpx.Client
    monkeypatch.setattr(zoj.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(receive), **kwargs))
    response = owner.post(f"/api/problems/{problem}/zoj-problems-publications",
        json={"job_id": job_id, "target_problem_id": target, "expected_revision": 3})
    assert response.status_code == 200, response.text
    assert response.json()["request_kind"] == "update" and len(seen) == 1


@pytest.mark.parametrize("source", [None, "contest"])
def test_editor_blocks_updates_from_unpinned_projects(owner, problem, monkeypatch, source):
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    job, _ = saved_package(problem, owner)
    if source:
        with SessionLocal() as db:
            db.add(ImportSource(problem_id=problem, kind=source, reference="17", revision=3))
            db.commit()
    monkeypatch.setattr(zoj_problems, "remote", lambda *a, **kw: pytest.fail("unexpected transfer"))
    url = f"/api/problems/{problem}/zoj-problems-publications"
    body = {"job_id": job, "target_problem_id": 17, "expected_revision": 3}
    assert owner.post(url, json=body).status_code == 409
    assert owner.post(url, json={**body, "base_kind": "managed"}).status_code == 422


@pytest.mark.parametrize("target", [
    {"target_problem_id": 17}, {"expected_revision": 3},
    {"target_problem_id": True, "expected_revision": 3}, {"target_problem_id": 1.5, "expected_revision": 3},
    {"target_problem_id": 0, "expected_revision": 3}, {"target_problem_id": 17, "expected_revision": 0},
    {"target_problem_id": 17, "expected_revision": True}, {"target_problem_id": "../17", "expected_revision": 3},
])
def test_editor_rejects_incomplete_or_invalid_update_targets_before_transfer(owner, problem, monkeypatch, target):
    called = []
    monkeypatch.setattr(zoj_problems, "verified_package", lambda *args: called.append(args))
    response = owner.post(f"/api/problems/{problem}/zoj-problems-publications", json={"job_id": "a" * 32, **target})
    assert response.status_code == 422 and not called


def test_editor_combines_publication_history_update_history_and_targets(owner, problem, monkeypatch):
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    old = {"id": "17", "status": "approved"}
    update = {"id": "b" * 32, "request_kind": "update", "status": "pending"}
    target = {"id": "17", "title": "Public", "revision": 3, "source_kind": "contest", "editor_project_id": None}
    def remote(method, path, user, **kwargs):
        assert method == "GET" and kwargs == {"timeout": 15, "purpose": zoj.PROBLEMS_BRIDGE_PURPOSE}
        assert path.endswith("source_problem_id=" + problem)
        return {"requests": [update], "targets": [target]} if path.startswith(zoj_problems.update_bridge_path) else {"requests": [old]}
    monkeypatch.setattr(zoj_problems, "remote", remote)
    response = owner.get(f"/api/problems/{problem}/zoj-problems-publications")
    assert response.status_code == 200
    assert response.json()["requests"] == [old, update] and response.json()["targets"] == [target]


def test_editor_blocks_unauthorized_or_unverified_publication(owner, clients, problem, monkeypatch):
    endpoint = f"/api/problems/{problem}/zoj-problems-publications"
    assert owner.get(endpoint).json() == {"configured": False, "requests": []}
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems-api.example.test/api")
    job_id, _ = saved_package(problem, owner)
    reader = clients("reader")
    assert owner.put(f"/api/problems/{problem}/accesses", json={"login": "reader", "role": "READ"}).status_code == 200
    assert reader.post(endpoint, json={"job_id": job_id}).status_code == 403
    assert reader.get(endpoint).status_code == 403
    assert owner.post(endpoint, json={"job_id": job_id, "email": "reader@example.com"}).status_code == 422
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        job.result = {"package": {**job.result["package"], "verified": False}}
        db.commit()
    response = owner.post(endpoint, json={"job_id": job_id})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "zoj_package_required"
