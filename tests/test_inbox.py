from pydantic import SecretStr
import pytest

from app import worker
from app.config import get_settings
from app.db import Access, ImportSource, Job, JobNotice, Problem, SessionLocal, User, now
from app.inbox_protocol import InboxRequest


@pytest.mark.parametrize("fail", [False, True])
def test_inbox_completion(owner, problem, monkeypatch, fail):
    with SessionLocal() as db:
        user = db.get(User, db.get(Problem, problem).owner_id)
        user.central_account_id = "my-account"
        job = Job(kind="verify", user_id=user.id, problem_id=problem, status="running", lease="lease",
                  document={}, document_hash="a"*64, workspace_version=0, revision=0, options={})
        db.add(job)
        db.commit()

    class Pipeline:
        def __init__(self, *args):
            self.result = {}

        def run(self):
            if fail:
                raise ValueError("private worker detail")
            return {"verified": True}

    monkeypatch.setattr(worker, "Pipeline", Pipeline)
    worker.process_job(job)
    worker.process_job(job)  # Stale leases must never duplicate a delivery.
    secret = SecretStr("g" * 40)
    monkeypatch.setattr(get_settings(), "auth_mode", "sso")
    monkeypatch.setattr(get_settings(), "sso_client_secret", secret)

    def send(action="list", account="my-account", service="editor", age=0):
        q = InboxRequest(account_id=account, action=action, issued_at=now()-age, notification_id=job.id)
        return owner.post("/api/internal/inbox", json=q.model_dump(),
                          headers={"X-ZOJ-Inbox": q.signature(service, secret)})

    assert send(service="contest").status_code == 401
    assert send(age=65).status_code == 401
    assert send(account="other").json()["items"] == []
    assert send("delete", account="other").status_code == 404
    feed = send().json()
    assert feed["unread_count"] == feed["total_count"] == 1
    assert feed["items"][0]["title"] == ("풀이 검증 실패" if fail else "풀이 검증 완료")
    assert feed["items"][0]["href"] == f"/problems/{problem}/invocations?job={job.id}"
    assert "private" not in str(feed)
    assert feed["items"][0]["body"] == "두 수의 합 · a-plus-b"
    with SessionLocal() as db:
        db.get(Problem, problem).slug = "zoj-" + "a"*32
        db.add(ImportSource(problem_id=problem, kind="managed", reference="80", revision=2))
        db.commit()
    item = send().json()["items"][0]
    assert item["body"] == "두 수의 합 · #00080"
    assert item["problem_code"] == "zoj-" + "a"*32
    for action, count in [("dismiss", 0), ("unread", 1), ("read-all", 0)]:
        assert send(action).status_code == 200
        assert send().json()["unread_count"] == count
    with SessionLocal() as db:
        access = db.get(Access, (problem, user.id))
        db.delete(access)
        db.commit()
        assert not send().json()["items"]
        db.add(Access(problem_id=problem, user_id=user.id, role="OWNER"))
        db.commit()
    assert send("delete").status_code == 200
    assert not send().json()["items"]
    with SessionLocal() as db:
        assert db.get(JobNotice, job.id).deleted
