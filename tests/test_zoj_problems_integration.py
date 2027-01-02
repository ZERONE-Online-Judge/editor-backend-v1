import json
from zipfile import ZipFile

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import zoj
from app.config import get_settings
from test_zoj import saved_package


@pytest.mark.parametrize("with_source", [False, True])
def test_signed_editor_package_becomes_public_after_review(owner, problem, tmp_path, monkeypatch, with_source):
    receiver = pytest.importorskip("problems_service.main")
    from problems_service import publications
    from problems_service.auth import Credential, ProblemsUser, fetch_identity
    from problems_service.config import settings as receiver_settings

    secret = SecretStr("isolated-editor-problems-integration-key")
    monkeypatch.setattr(receiver_settings, "data_dir", tmp_path)
    monkeypatch.setattr(receiver_settings, "editor_secret", secret)
    monkeypatch.setattr(publications.core_judge, "enabled", lambda: True)
    monkeypatch.setattr(publications.sso, "enabled", lambda: True)
    monkeypatch.setattr(get_settings(), "problems_api_url", "https://problems.example.test/api")
    monkeypatch.setattr(get_settings(), "problems_bridge_secret", secret)

    author = ProblemsUser(account_id="test-author", handle="author")
    reviewer = ProblemsUser(account_id="test-reviewer", handle="reviewer", is_service_master=True)
    registered = False
    validations = []

    def fake_identity(credential: Credential):
        if credential and credential.credentials == "test-reviewer":
            return reviewer
        if credential and credential.credentials == "test-author":
            return author
        raise HTTPException(401, detail="Authentication required")

    def author_lookup(action, values):
        if action == "public-profiles":
            assert values == {"account_ids": [author.account_id]}
            return {"profiles": {author.account_id: {"handle": "current_author"}}}
        if action == "author-access":
            assert values == {"account_id": author.account_id}
            return {"account_id": author.account_id, "permissions": []}
        assert action == "accounts/by-email"
        assert values == {"email": "author@example.com"}
        if not registered:
            raise HTTPException(404, detail="Account not found")
        return author.model_dump()

    def validate_package(source):
        with ZipFile(source) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format"] == "zoj-problem" and manifest["version"] == 1
        assert manifest["testcase_sets"][0]["testcases"]
        assert any(item["category"] == "package-files/checker" for item in manifest["assets"])
        document = manifest["problem"]
        validations.append(document["title"])
        return {
            "document": {**document, "languages": ["cpp17"], "default_language": "ko", "translations": {}, "assets": {}},
            "judge": {"subtasks": [], "testcases": [{}], "resources": [{"role": "checker", "source_language": "cpp17"}]},
        }

    monkeypatch.setitem(receiver.app.dependency_overrides, fetch_identity, fake_identity)
    monkeypatch.setattr(publications.sso, "call", author_lookup)
    monkeypatch.setattr(publications.core_judge, "validate_package", validate_package)
    job_id, package = saved_package(problem, owner)
    editor_route = f"/api/problems/{problem}/zoj-problems-publications"
    bridge_route = f"/api/editor/problems/publication-requests?source_problem_id={problem}&source_revision=0"
    author_header = {"Authorization": "Bearer test-author"}
    reviewer_header = {"Authorization": "Bearer test-reviewer"}

    with TestClient(receiver.app) as problems:
        http_client = httpx.Client

        def forward(request):
            assert request.url.host == "problems.example.test"
            response = problems.request(
                request.method, request.url.raw_path.decode(), headers=request.headers, content=request.read(),
            )
            return httpx.Response(response.status_code, content=response.content, headers=response.headers)

        monkeypatch.setattr(zoj.httpx, "Client", lambda **options: http_client(transport=httpx.MockTransport(forward), **options))
        direct = problems.post(bridge_route, headers={**author_header, "Content-Type": "application/zip"}, content=package.read_bytes())
        assert direct.status_code == 401
        assert owner.get(editor_route).json()["requests"] == []
        blocked = owner.post(editor_route, json={"job_id": job_id})
        assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "problems_handle_required"

        registered = True
        body = {"job_id": job_id}
        if with_source:
            body.update(contest_title="Example Cup", credit_author=True, source_path={
                "year": 2027, "entries": [{"stage": "본선", "division": "Open", "code": "B"}],
            })
        search = editor_route.replace("publications", "sources") + "?q=Example"
        request = owner.post(editor_route, json=body)
        assert request.status_code == 200, request.text
        pending = request.json()
        assert pending["status"] == "pending" and pending["source_revision"] == 0
        if with_source:
            assert owner.get(search).json() == {"sources": []}
        assert owner.post(editor_route, json=body).json()["id"] == pending["id"]
        assert validations == [pending["title"]]
        assert problems.get("/api/me/publications").status_code == 401
        [author_request] = problems.get("/api/me/publications", headers=author_header).json()["items"]
        assert author_request["id"] == pending["id"] and author_request["source_problem_id"] == problem
        assert problems.get("/api/me/publications", headers=reviewer_header).json()["items"] == []
        assert problems.get("/api/problems").json()["items"] == []
        assert problems.get(f"/api/problems/{pending['id']}").status_code == 404

        review_route = f"/api/reviews/{pending['id']}"
        approval = {"decision": "approve", "note": "공개 자료 검토 완료"}
        assert problems.post(review_route, headers=author_header, json=approval).status_code == 403
        assert problems.post(review_route, headers=reviewer_header, json=approval).status_code == 200
        [published] = owner.get(editor_route).json()["requests"]
        assert published["status"] == "approved" and published["problem_id"] == pending["id"]
        assert published["review_note"] == approval["note"]
        public_result = problems.get(f"/api/problems/{published['problem_id']}")
        assert public_result.status_code == 200, public_result.text
        assert public_result.json()["title"] == pending["title"]
        assert public_result.json()["contributors"] == [{"kind": "author", "handle": "current_author"}]
        if with_source:
            [match] = owner.get(search).json()["sources"]
            assert match["series"] == "Example Cup" and match["year"] == 2027
            path = public_result.json()["source_path"]
            assert path["name"] == "Example Cup" and path["year"] == 2027
            assert path["sections"] == body["source_path"]["entries"]
        assert "judge_spec" not in public_result.json()

        # Transfer the approved copy through the real signed API, then
        # check that the new project can only propose a revision to this ID.
        transfer = problems.post(f"/api/problems/{published['problem_id']}/editor-transfer", headers=author_header)
        assert transfer.status_code == 200, transfer.text
        reopened = owner.post("/api/imports/source", json={"kind": "problems", "token": transfer.json()["token"]})
        assert reopened.status_code == 200, reopened.text
        draft = reopened.json()["id"]
        assert draft != problem
        endpoint = f"/api/problems/{draft}/zoj-problems-publications"
        history = owner.get(endpoint).json()
        assert history["base_revision"] == 1
        assert [row["id"] for row in history["targets"]] == [published["problem_id"]]
        job, _ = saved_package(draft, owner)
        request = owner.post(endpoint, json={"target_problem_id": published["problem_id"],
                                             "expected_revision": 1, "job_id": job})
        assert request.status_code == 200, request.text
        assert request.json()["status"] == "pending" and request.json()["base_revision"] == 1
