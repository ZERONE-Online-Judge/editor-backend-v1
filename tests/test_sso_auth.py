import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app import shared_auth, sso_auth
from app.auth_preflight import main as auth_preflight
from app.config import get_settings
from app.db import Access, Folder, Issue, Job, Problem, Revision, SessionLocal, User, now

SECRET = "test-independent-editor-service-key"
TOKEN = "opaque-test-identity-cookie"
SESSION_ID = "b" * 32


def account(email, handle, **values):
    return {
        "account_id": str(uuid4()),
        "email": email,
        "display_name": "공통 계정",
        "handle": handle,
        "is_service_master": False,
        **values,
    }


@pytest.fixture
def central(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_mode", "sso")
    monkeypatch.setattr(settings, "sso_api_url", "https://identity.internal/api")
    monkeypatch.setattr(settings, "sso_public_origin", "https://sso.zoj.kr")
    monkeypatch.setattr(settings, "sso_client_secret", SecretStr(SECRET))
    identity = account("author@example.com", "7ranger", is_service_master=True)
    state = {"identity": identity, "active": True, "error": None, "calls": [], "accounts": [identity]}

    def receive(request):
        assert request.url.host == "identity.internal"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        assert "cookie" not in request.headers
        action = request.url.path.removeprefix("/api/services/editor/")
        values = json.loads(request.content)
        state["calls"].append((action, values))
        if state["error"]:
            return httpx.Response(401, json={"error": {"code": state["error"], **state.get("error_fields", {})}})
        if action == "logout":
            assert values == {"session_token": TOKEN}
            state["active"] = False
            return httpx.Response(200, json={"data": {"revoked": True}})
        if action.startswith("accounts/by-"):
            field = action.split("by-")[1]
            for record in state["accounts"]:
                if record[field] == values[field]:
                    return httpx.Response(200, json={"data": record})
            return httpx.Response(404, json={"error": {"code": "account_not_found"}})
        has_session = action == f"sessions/{SESSION_ID}/introspect" or values.get("session_token") == TOKEN
        if not (has_session and state["active"]):
            return httpx.Response(401, json={"error": {"code": "authentication_required"}})
        if action == "profile":
            identity["display_name"] = values["display_name"]
        return httpx.Response(200, json={"data": {**identity, "session_id": SESSION_ID, "expires_at": now() + 3600}})

    with httpx.Client(transport=httpx.MockTransport(receive)) as upstream:
        monkeypatch.setattr(sso_auth, "client", lambda: upstream)
        yield state


def test_login_redirect_preserves_editor_path_without_credentials(client, central):
    response = client.get("/api/auth/redirect", params={"next": "/problems/123?file=a.cpp#source"}, follow_redirects=False)
    assert response.status_code == 302
    url = urlsplit(response.headers["location"])
    assert (url.scheme, url.hostname, url.path) == ("https", "sso.zoj.kr", "/login")
    assert parse_qs(url.query) == {"client": ["editor"], "next": ["/problems/123?file=a.cpp#source"]}
    response = client.get("/api/auth/security", params={"section": "profile", "next": "//example.com"}, follow_redirects=False)
    url = urlsplit(response.headers["location"])
    assert url.path == "/account"
    assert parse_qs(url.query) == {"client": ["editor"], "next": ["/problems"]}
    assert client.get("/api/auth/password").status_code == 409
    assert client.get("/api/auth/config").json()["mode"] == "sso"


def test_new_session_reuses_project_owner_and_leaves_legacy_aliases(problem, owner, clients, request, monkeypatch):
    unrelated = clients("7ranger")
    central = request.getfixturevalue("central")
    name = "긴" * 120
    central["identity"]["display_name"] = name
    with SessionLocal() as db:
        local_id = db.get(Problem, problem).owner_id
        legacy_name = db.get(User, local_id).display_name

    assert owner.get("/api/auth/me").status_code == 401
    assert unrelated.get("/api/auth/me").status_code == 401
    owner.cookies.set("zoj_sso", "legacy-credential")
    assert owner.get("/api/auth/me").status_code == 401
    assert central["calls"] == []
    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    profile = owner.get("/api/auth/me").json()
    assert profile == {
        "id": local_id, "account_id": central["identity"]["account_id"],
        "email": "author@example.com", "display_name": name,
        "handle": "7ranger", "is_service_master": True,
    }
    project = owner.get(f"/api/problems/{problem}").json()["problem"]
    assert project["role"] == "OWNER"
    assert project["owner_name"] == "7ranger"
    assert owner.get(f"/api/problems/{problem}/revisions").json()[0]["author"] == "7ranger"
    assert owner.get(f"/api/problems/{problem}/revision-status").json()["author"] == "7ranger"
    preview = owner.get(f"/api/problems/{problem}/revision-preview", params={"from_revision": -1})
    assert preview.json()["commits"]["items"][0]["author"] == "7ranger"
    assert owner.get("/api/service-master/problems").status_code == 200
    with SessionLocal() as db:
        linked = db.get(User, local_id)
        assert linked.handle == "author"
        assert linked.display_name == legacy_name
        assert linked.sso_display_name == name
        assert db.scalar(select(User.public_display_name).where(User.id == local_id)) == name
        assert linked.public_account_label == "7ranger"
        assert db.scalar(select(User.public_account_label).where(User.id == local_id)) == "7ranger"
        assert db.scalar(select(User).where(User.handle == "7ranger")).central_account_id is None
        monkeypatch.setattr(get_settings(), "auth_mode", "zoj")
        assert linked.public_display_name == legacy_name
        assert linked.public_account_label == legacy_name
        assert db.scalar(select(User.public_display_name).where(User.id == local_id)) == legacy_name


def test_warm_sso_session_refreshes_temporary_id_without_relinking_user(problem, owner, clients, request):
    folder = owner.post("/api/folders", json={"name": "기존 폴더"}).json()["id"]
    clients("reviewer")
    accesses = f"/api/problems/{problem}/accesses"
    assert owner.put(accesses, json={"login": "reviewer", "role": "READ"}).status_code == 200
    temporary_handle = "editor-0000000001"
    registered_handle = "code.maker"
    with SessionLocal.begin() as db:
        user_id = db.get(Problem, problem).owner_id
        db.get(User, user_id).handle = temporary_handle
        shadow = User(email="shadow@example.com", handle=registered_handle, display_name="다른 계정")
        db.add(shadow)
        db.flush()
        shadow_id = shadow.id
    assert owner.get("/api/auth/me").json()["handle"] == temporary_handle

    central = request.getfixturevalue("central")
    central["identity"]["handle"] = None
    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    assert owner.get("/api/auth/me").json()["handle"] == ""

    central["identity"]["handle"] = registered_handle
    profile = owner.get("/api/auth/me").json()
    assert profile["handle"] == registered_handle
    assert profile["id"] == user_id
    assert profile["account_id"] == central["identity"]["account_id"]
    assert owner.get(f"/api/problems/{problem}").json()["problem"]["owner"] == registered_handle

    # An older request may still hold the pre-enrollment SSO profile.
    central["identity"]["handle"] = None
    assert owner.get("/api/auth/me").json()["handle"] == registered_handle
    with SessionLocal() as db:
        assert db.get(User, user_id).handle == temporary_handle
        assert db.get(User, shadow_id).central_account_id is None
        assert db.get(Problem, problem).owner_id == user_id
        assert db.get(Revision, (problem, 0)).author_id == user_id
        assert db.get(Folder, folder).user_id == user_id
        assert db.scalar(select(Access).where(Access.problem_id == problem, Access.role == "READ"))


def test_changed_sso_id_rejects_out_of_order_session_profiles(problem, owner, request):
    central = request.getfixturevalue("central")
    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    original = owner.get("/api/auth/me").json()
    assert original["handle"] == "7ranger"
    identity = central["identity"]
    original_profile = dict(identity)

    changed_at = 1_760_000_000
    identity.update(handle="new.code", handle_changed_at=changed_at)
    current = owner.get("/api/auth/me").json()
    assert current["handle"] == "new.code"
    assert (current["id"], current["account_id"]) == (original["id"], original["account_id"])

    identity.clear()
    identity.update(original_profile)
    assert owner.get("/api/auth/me").json()["handle"] == "new.code"
    identity.update(handle="previous.code", handle_changed_at=changed_at - 2_592_000)
    assert owner.get(f"/api/problems/{problem}").json()["problem"]["owner"] == "new.code"


def test_concurrent_refresh_with_stale_row_cannot_overwrite_new_sso_id(request):
    central = request.getfixturevalue("central")
    identity = central["identity"]
    with SessionLocal() as db:
        linked = shared_auth.sync_user(db, identity, sso_profile=True)
        user_id = linked.id

    changed_at = 1_760_000_000
    with SessionLocal() as delayed:
        old_row = delayed.get(User, user_id)
        assert old_row.sso_handle == "7ranger"
        with SessionLocal() as current:
            shared_auth.sync_user(current, {**identity, "handle": "new.code", "handle_changed_at": changed_at},
                                  sso_profile=True)
        old_record = {**identity, "handle": "older.code", "handle_changed_at": changed_at - 2_592_000}
        assert shared_auth.sync_sso_handle(delayed, old_row, old_record) is False
        assert old_row.sso_handle == "new.code"


def test_issue_comments_keep_text_without_exposing_old_names_or_author_ids(problem, owner, request):
    base = f"/api/problems/{problem}/issues"
    issue = owner.post(base, json={"title": "검수 의견", "content": "재현 조건"}).json()
    path = f"{base}/{issue['id']}"
    with SessionLocal.begin() as db:
        stored = db.get(Issue, issue["id"])
        author_id = stored.author_id
        historical = {"author": "이전 실명", "content": "원래 댓글", "changes": [], "created_at": 15}
        stored.comments = [historical]

    assert owner.get(base).json()[0]["comments"] == [historical]
    request.getfixturevalue("central")
    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    updated = owner.patch(path, json={"comment": "새 댓글"})
    assert updated.status_code == 200, updated.text
    data = updated.json()
    assert data["author"] == "7ranger"
    assert data["comments"][0] == {**historical, "author": "이전 작성자"}
    assert data["comments"][1]["author"] == "7ranger"
    assert data["comments"][1]["content"] == "새 댓글"
    assert "author_id" not in data["comments"][1]
    assert owner.get(base).json()[0]["comments"] == data["comments"]
    with SessionLocal() as db:
        comments = db.get(Issue, issue["id"]).comments
        assert comments[0] == historical
        assert comments[1]["author_id"] == author_id


def test_job_history_identifies_authors_by_handle_after_sso_cutover(problem, owner, request):
    with SessionLocal.begin() as db:
        historical = User(email="reviewer@example.com", handle="reviewer", display_name="지난 작업 작성자")
        db.add(historical)
        db.flush()
        project = db.get(Problem, problem)
        job = Job(problem_id=problem, user_id=historical.id, kind="verify", status="completed",
                  document=project.document, document_hash="0" * 64, workspace_version=0, revision=0)
        db.add(job)
        db.flush()
        job_id = job.id

    base = f"/api/problems/{problem}/jobs"
    assert owner.get(base).json()[0]["requester"]["display_name"] == "지난 작업 작성자"
    request.getfixturevalue("central")
    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    value = owner.get(base).json()[0]
    assert value["requester"]["display_name"] == "아이디 미등록"
    assert value["requester"]["handle"] == ""
    comment_path = f"{base}/{job_id}/comments"
    comment = owner.post(comment_path, json={"content": "새 검수 의견"})
    assert comment.status_code == 201, comment.text
    assert comment.json()["author"] == "7ranger"
    assert owner.get(comment_path).json() == [comment.json()]


def test_identity_does_not_reassign_a_differently_linked_account(client, central):
    original = str(uuid4())
    with SessionLocal.begin() as db:
        db.add(User(email="author@example.com", handle="author", display_name="기존 이름", central_account_id=original))
    client.cookies.set(sso_auth.COOKIE, TOKEN)
    result = client.get("/api/auth/me")
    assert result.status_code == 409
    assert result.json()["error"]["code"] == "account_link_conflict"
    with SessionLocal() as db:
        assert db.scalar(select(User)).central_account_id == original


def test_identity_profile_and_logout_follow_central_account(client, central):
    client.cookies.set(sso_auth.COOKIE, TOKEN)
    assert client.get("/api/auth/me").status_code == 200
    profile = client.patch("/api/auth/profile", json={"display_name": "바뀐 이름", "handle": "Another.Name"})
    assert profile.status_code == 200
    assert profile.json()["display_name"] == "바뀐 이름"
    assert profile.json()["handle"] == central["identity"]["handle"]
    assert ("profile", {"session_token": TOKEN, "display_name": "바뀐 이름", "handle": "another.name"}) in central["calls"]
    logout = client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert f"{sso_auth.COOKIE}=" in logout.headers["set-cookie"]
    client.cookies.set(sso_auth.COOKIE, TOKEN)
    assert client.get("/api/auth/me").status_code == 401
    central["error"] = "client_unauthorized"
    assert client.get("/api/auth/me").status_code == 503


def test_preflight_requires_an_authenticated_service(central, capsys):
    auth_preflight()
    assert "verified" in capsys.readouterr().out
    central["error"] = "client_unauthorized"
    with pytest.raises(SystemExit, match="preflight failed"):
        auth_preflight()


def test_revocation_stream_uses_service_introspection(central, monkeypatch):
    central["active"] = False

    async def connected():
        return False

    async def wait(_):
        return None

    async def read():
        request = SimpleNamespace(is_disconnected=connected)
        return [message async for message in sso_auth.session_events(request, SESSION_ID)]

    monkeypatch.setattr(sso_auth.asyncio, "sleep", wait)
    assert asyncio.run(read()) == ["event: session_revoked\ndata: {}\n\n"]
    assert central["calls"] == [(f"sessions/{SESSION_ID}/introspect", {})]


def test_existing_identity_loses_master_access_and_receives_suspension_reason(client, central, monkeypatch):
    reason = "계정 확인 필요\n고객지원으로 문의해 주세요."
    client.cookies.set(sso_auth.COOKIE, TOKEN)
    assert client.get("/api/service-master/problems").status_code == 200
    central["identity"]["is_service_master"] = False
    assert client.get("/api/service-master/problems").status_code == 403

    central["error"] = "account_suspended"
    central["error_fields"] = {"details": {"reason": reason}}
    response = client.get("/api/auth/me")
    assert response.status_code == 401
    assert response.json()["error"] == {
        "code": "account_suspended", "message": "계정이 정지되었습니다.", "details": {"reason": reason},
    }

    async def connected():
        return False

    async def wait(_):
        return None

    async def read():
        request = SimpleNamespace(is_disconnected=connected)
        return [message async for message in sso_auth.session_events(request, SESSION_ID)]

    monkeypatch.setattr(sso_auth.asyncio, "sleep", wait)
    events = asyncio.run(read())
    assert len(events) == 1
    name, payload = events[0].splitlines()[:2]
    assert name == "event: session_revoked"
    assert json.loads(payload.removeprefix("data: ")) == {"code": "account_suspended", "reason": reason}


def test_sharing_resolves_common_id_and_preserves_existing_grants(problem, owner, clients, request):
    clients("7delegate")
    clients("reviewer")
    clients("legacy")
    central = request.getfixturevalue("central")
    reviewer = account("reviewer@example.com", "7delegate")
    publicless = account("legacy@example.com", None)
    central["accounts"].extend([reviewer, publicless])
    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    endpoint = f"/api/problems/{problem}/accesses"
    assert owner.put(endpoint, json={"login": "@7Delegate"}).status_code == 200
    assert owner.put(endpoint, json={"login": "legacy"}).status_code == 404
    assert owner.put(endpoint, json={"login": "legacy@example.com"}).status_code == 200
    with SessionLocal() as db:
        recipient_id = db.scalar(select(User.id).where(User.email == reviewer["email"]))
        unregistered_id = db.scalar(select(User.id).where(User.email == publicless["email"]))
        shadow_id = db.scalar(select(User.id).where(User.email == "7delegate@example.com"))
        assert db.get(Access, (problem, recipient_id)) is not None
        assert db.get(Access, (problem, shadow_id)) is None
    assert owner.put(endpoint, json={"user_id": shadow_id}).status_code == 404
    assert owner.put(endpoint, json={"user_id": unregistered_id, "role": "NONE"}).status_code == 200
    with SessionLocal() as db:
        assert db.get(Access, (problem, unregistered_id)) is None


def test_dotted_id_refreshes_linked_collaborator_and_resolves_invite(problem, owner, clients, request):
    clients("reviewer")
    folder = owner.post("/api/shared-folders", json={"name": "공유 폴더"}).json()["id"]
    central = request.getfixturevalue("central")
    reviewer = account("reviewer@example.com", ".reviewer")
    central["accounts"].append(reviewer)
    with SessionLocal.begin() as db:
        member = db.scalar(select(User).where(User.email == reviewer["email"]))
        member.central_account_id = reviewer["account_id"]
        member_id = member.id

    owner.cookies.set(sso_auth.COOKIE, TOKEN)
    accesses = f"/api/problems/{problem}/accesses"
    assert owner.put(accesses, json={"login": "@.Reviewer", "role": "WRITE"}).status_code == 200
    access = next(item for item in owner.get(accesses).json() if item["user_id"] == member_id)
    assert access["handle"] == access["display_name"] == ".reviewer"
    assert owner.put(accesses, json={"login": "reviewer"}).status_code == 404
    issue = owner.post(f"/api/problems/{problem}/issues",
                       json={"title": "검수", "content": "검수 조건", "assignee": "@.Reviewer"})
    assert issue.status_code == 201, issue.text
    assert issue.json()["assignee"] == ".reviewer"

    invite = owner.post(f"/api/shared-folders/{folder}/invitations", json={"login": "@.Reviewer"})
    assert invite.status_code == 201, invite.text
    pending = owner.get(f"/api/shared-folders/{folder}/members").json()["invitations"]
    assert pending[0]["email"] == reviewer["email"]
    assert ("accounts/by-handle", {"handle": ".reviewer"}) in central["calls"]
    with SessionLocal() as db:
        member = db.get(User, member_id)
        assert (member.handle, member.sso_handle) == ("reviewer", ".reviewer")
