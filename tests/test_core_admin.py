from pydantic import SecretStr

from app.config import get_settings
from app.db import Job, Problem, SessionLocal


PREFIX = "/api/internal/core-admin"
TOKEN = "editor-core-admin-bridge-test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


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
