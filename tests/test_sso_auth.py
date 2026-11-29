import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app import sso_auth
from app.auth_preflight import main as auth_preflight
from app.config import get_settings
from app.db import Access, Problem, SessionLocal, User, now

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
            return httpx.Response(401, json={"error": {"code": state["error"]}})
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
    assert project["owner_name"] == name
    assert owner.get("/api/service-master/problems").status_code == 200
    with SessionLocal() as db:
        linked = db.get(User, local_id)
        assert linked.handle == "author"
        assert linked.display_name == legacy_name
        assert linked.sso_display_name == name
        assert db.scalar(select(User.public_display_name).where(User.id == local_id)) == name
        assert db.scalar(select(User).where(User.handle == "7ranger")).central_account_id is None
        monkeypatch.setattr(get_settings(), "auth_mode", "zoj")
        assert linked.public_display_name == legacy_name
        assert db.scalar(select(User.public_display_name).where(User.id == local_id)) == legacy_name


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
    profile = client.patch("/api/auth/profile", json={"display_name": "바뀐 이름", "handle": "Another"})
    assert profile.status_code == 200
    assert profile.json()["display_name"] == "바뀐 이름"
    assert profile.json()["handle"] == central["identity"]["handle"]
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
