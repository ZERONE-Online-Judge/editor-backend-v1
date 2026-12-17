import pytest
from pydantic import ValidationError

from app.db import Job, Problem, SessionLocal, User
from app.jobs import JobRequest, _create_job
from app.worker import claim_job
from test_reviewer_invocations import committed_problem


def test_collection_batch_is_not_an_http_option():
    for extra in ({"collection_batch": True}, {"options": {"collection_batch": True}}):
        with pytest.raises(ValidationError):
            JobRequest(kind="verify", version=0, **extra)


def test_collection_queue_does_not_fill_manual_slots(owner, problem):
    committed_problem(owner, problem)
    request = dict(kind="verify", version=0, revision=0, reuse=False, options={"snapshot": "committed"})
    with SessionLocal() as db:
        user = db.get(User, db.get(Problem, problem).owner_id)
        for _ in range(6):
            job = _create_job(problem, JobRequest(**request), user, db,
                              from_committed_revision=True, collection_batch=True)
            assert db.get(Job, job["id"]).options["collection_batch"]
    expected = set()
    for _ in range(5):
        response = owner.post(f"/api/problems/{problem}/jobs", json=request)
        assert response.status_code == 202, response.text
        expected.add(response.json()["id"])
    assert owner.post(f"/api/problems/{problem}/jobs", json=request).status_code == 429
    assert {claim_job().id for _ in range(5)} == expected
    assert claim_job().options["collection_batch"]
