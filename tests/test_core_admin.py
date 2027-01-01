from pydantic import SecretStr

from app.config import get_settings
from app.db import Job, Problem, SessionLocal, User


PREFIX = "/api/internal/core-admin"
TOKEN = "editor-core-admin-bridge-test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_storage_reports_only_editor_data_filesystem(client, monkeypatch):
    import shutil

    settings = get_settings()
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    assert client.get(PREFIX + "/overview").status_code == 401
    usage = shutil.disk_usage(settings.data_dir)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage if path == settings.data_dir else None)
    assert client.get(PREFIX + "/overview", headers=AUTH).json()["data"]["storage"] == {"data_disk": usage._asdict()}

    def unavailable(_path):
        raise OSError

    monkeypatch.setattr(shutil, "disk_usage", unavailable)
    assert client.get(PREFIX + "/overview", headers=AUTH).json()["data"]["storage"] == {}


def test_core_bridge_keeps_existing_editor_metadata_and_job_projection(client, problem, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "core_admin_token", None)
    assert client.get(PREFIX + "/overview", headers=AUTH).status_code == 503
    monkeypatch.setattr(settings, "core_admin_token", SecretStr(TOKEN))
    for path in ("/overview", "/projects", "/projects/" + problem, "/jobs", "/jobs/" + "a" * 32):
        assert client.get(PREFIX + path).status_code == 401

    with SessionLocal.begin() as db:
        project = db.get(Problem, problem)
        job = Job(
            problem_id=problem, user_id=project.owner_id, kind="verify", status="queued",
            document={"private": "fixture-source-should-not-expose"}, document_hash="0" * 64,
            workspace_version=1, revision=0,
        )
        db.add(job)
        db.flush()
        job_id = job.id

    response = client.get(PREFIX + "/overview?days=2", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    value = response.json()["data"]
    assert value["service"] == "editor"
    assert value["summary"]["projects"] == value["summary"]["authors"] == 1
    assert value["breakdowns"]["job_kind"] == {"verify": 1}
    assert value["series"]["jobs"][-1]["count"] == 1
    assert value["recent"]["jobs"][0]["id"] == job_id

    projects = client.get(PREFIX + "/projects", headers=AUTH)
    assert projects.status_code == 200, projects.text
    assert projects.json()["items"][0]["id"] == problem
    assert client.get(PREFIX + "/projects/" + problem, headers=AUTH).json()["problem"]["id"] == problem
    history = client.get(PREFIX + "/jobs?status=queued", headers=AUTH)
    assert history.status_code == 200, history.text
    assert history.json()["summary"]["queued"] == 1
    assert history.json()["items"][0]["id"] == job_id
    detail = client.get(PREFIX + "/jobs/" + job_id, headers=AUTH)
    assert detail.status_code == 200, detail.text
    for payload in (response.text, projects.text, history.text, detail.text):
        assert TOKEN not in payload
        assert "fixture-source-should-not-expose" not in payload


def test_core_user_activity_uses_exact_identity_and_only_bounded_metadata(client, problem, monkeypatch):
    monkeypatch.setattr(get_settings(), "core_admin_token", SecretStr(TOKEN))
    core_id = "66872f1c-a5de-42e6-87c0-c7af8cae5a37"
    unknown_id = "f92d5369-7c4c-42f6-bf45-dc8255bce4b4"
    other_core_id = "43b2599f-a64d-49ad-adc0-aa628c12e84b"
    with SessionLocal.begin() as db:
        project = db.get(Problem, problem)
        owner = db.get(User, project.owner_id)
        owner.central_account_id = core_id
        legacy = User(email="Legacy@example.com", display_name="Legacy", handle="legacy")
        other = User(
            email="other@example.com", display_name="Other", handle="other", central_account_id=other_core_id,
        )
        db.add_all([legacy, other])
        db.flush()
        for index, actor in enumerate([owner] * 27 + [legacy, other]):
            db.add(Job(
                id=f"{index:032x}", user_id=actor.id, problem_id=problem, kind="verify", status="completed",
                created_at=100 + index // 2, document={"loaded_source": "must-not-leave-editor"},
                document_hash="0" * 64, workspace_version=1, revision=0, result={"hidden": "private-job-output"},
                lease="must-not-leave-editor",
            ))

    path = PREFIX + "/user-activity"
    query = {"account_id": core_id, "email": "LEGACY@EXAMPLE.COM"}
    assert client.get(path, params=query).status_code == 401
    assert client.get(path, headers=AUTH, params={**query, "account_id": "invalid"}).status_code == 422
    response = client.get(path, headers=AUTH, params=query)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    entries = response.json()["data"]
    assert [entry["id"] for entry in entries] == [f"{index:032x}" for index in range(26, 1, -1)]
    assert entries[0] == {
        "id": f"{26:032x}", "action": "verify", "occurred_at": 113, "context": "두 수의 합 · a-plus-b",
    }
    for forbidden in ("must-not-leave-editor", "private-job-output", TOKEN):
        assert forbidden not in response.text

    def requested(email):
        return client.get(path, headers=AUTH, params={"account_id": unknown_id, "email": email}).json()

    assert requested("LEGACY@EXAMPLE.COM") == {"data": [{
        "id": f"{27:032x}", "action": "verify", "occurred_at": 113, "context": "두 수의 합 · a-plus-b",
    }]}
    assert requested("other@example.com") == {"data": []}
    assert requested("legac@example.com") == {"data": []}
    with SessionLocal.begin() as db:
        db.add(User(email="legacy@example.com", display_name="Duplicate", handle="duplicate"))
    assert requested("LEGACY@EXAMPLE.COM") == {"data": []}


def test_activity_separates_operations_and_execution(client, problem, monkeypatch):
    monkeypatch.setattr(get_settings(), "core_admin_token", SecretStr(TOKEN))
    owner = "66872f1c-a5de-42e6-87c0-c7af8cae5a37"
    with SessionLocal.begin() as db:
        project = db.get(Problem, problem)
        user = db.get(User, project.owner_id)
        user.central_account_id = owner
        account = {"account_id": owner, "email": user.email}
        db.add(Job(problem_id=problem, user_id=user.id, kind="verify", document={"secret": "private-code"},
                   document_hash="0" * 64, workspace_version=1, revision=0))
    assert client.post(PREFIX + "/account-history", json={"accounts": [account]}).status_code == 401
    report = client.post(PREFIX + "/account-history", json={"accounts": [account]}, headers=AUTH).json()["data"]
    assert report[owner]["projects"] == report[owner]["jobs"] == 1
    def page(**values):
        response = client.post(PREFIX + "/activity", json=values, headers=AUTH)
        assert response.status_code == 200 and "private-code" not in response.text and account["email"] not in response.text
        return response.json()["data"]
    assert page(account=account, limit=1)["more"]
    assert page(account=account, offset=1)["items"]
    assert page(account=account, kind="execution")["items"][0]["actor"] == owner
    assert "a-plus-b" not in str(page(kind="execution", titles=False))
    assert "두 수의 합 · a-plus-b" in page(kind="execution", titles=True)["items"][0]["context"]
    assert page(kind="operation")["items"][0]["action"] == "project_created"
    assert not page(account={**account, "account_id": "f92d5369-7c4c-42f6-bf45-dc8255bce4b4"})["items"]
