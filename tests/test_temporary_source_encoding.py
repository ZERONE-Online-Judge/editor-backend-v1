import json

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.db import Blob, SessionLocal
from app.jobs import TemporarySolution
from app.judge_catalog import ACTIVE_LANGUAGES, source_filename
from tests.test_single_verification import payload, seeded


@pytest.mark.parametrize("language", ACTIVE_LANGUAGES)
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_all_profiles_enforce_temporary_source_utf8_bytes(owner, problem, language, delta):
    text = "한" * (1048576 // 3) + "x" * (1 + delta)
    assert len(text.encode()) == 1048576 + delta
    state = seeded(owner, problem)
    values = payload(state["version"], language=language)
    values["options"]["temporary_solutions"][0]["content"] = text
    response = owner.post(f"/api/problems/{problem}/jobs", json=values)
    assert response.status_code == (413 if delta > 0 else 202), response.text
    if delta > 0:
        assert owner.get(f"/api/problems/{problem}/jobs").json() == []


def test_invalid_unicode_rejects_without_job_or_source_blob(owner, problem):
    state = seeded(owner, problem)
    with SessionLocal() as db:
        blobs_before = db.scalar(select(func.count()).select_from(Blob))
    request = payload(state["version"])
    request["options"]["temporary_solutions"][0]["content"] = "\ud800"
    response = owner.post(f"/api/problems/{problem}/jobs", content=json.dumps(request).encode(),
                          headers={"content-type": "application/json"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "invalid_request"
    assert owner.get(f"/api/problems/{problem}/jobs").json() == []
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Blob)) == blobs_before
