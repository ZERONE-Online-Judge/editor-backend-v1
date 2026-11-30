from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import core_judge, public_judge_status
from app.main import app


STATUS = "/api/public/judge-status"
UNAVAILABLE = {
    "error": {"code": "judge_status_unavailable", "message": "채점 서버 연결 상태를 확인하지 못했습니다."},
}


def test_public_status_is_anonymous_reports_real_zero_and_keeps_original_sample_time(monkeypatch):
    clock = 100.0
    calls = []
    counts = iter([0, 4])
    monkeypatch.setattr(public_judge_status, "monotonic", lambda: clock)

    def capabilities(method, path, *, timeout):
        calls.append((method, path, timeout))
        return {"online_nodes": next(counts), "runtime_revision": "internal", "queued_jobs": 18}

    monkeypatch.setattr(core_judge, "request", capabilities)
    with TestClient(app) as client:
        response = client.get(STATUS)
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        data = response.json()["data"]
        assert set(data) == {"active_node_count", "updated_at"}
        assert data["active_node_count"] == 0
        assert datetime.fromisoformat(data["updated_at"]).tzinfo == timezone.utc
        clock += 14
        assert client.get(STATUS).json() == {"data": data}
        assert calls == [("GET", "/capabilities", 3)]
        clock += 1
        assert client.get(STATUS).json()["data"]["active_node_count"] == 4
        assert len(calls) == 2
        assert client.get("/api/execution-environment").status_code == 401


@pytest.mark.parametrize("result", [None, [], {}, {"online_nodes": True}, {"online_nodes": -1}, {"online_nodes": "2"}])
def test_invalid_editor_count_is_unavailable(monkeypatch, result):
    monkeypatch.setattr(core_judge, "request", lambda *_args, **_kwargs: result)
    with TestClient(app) as client:
        response = client.get(STATUS)
        assert response.status_code == 503 and response.json() == UNAVAILABLE


def test_core_failure_is_cached_briefly_and_cannot_report_an_expired_count(monkeypatch):
    clock = 100.0
    count = 4
    calls = 0
    monkeypatch.setattr(public_judge_status, "monotonic", lambda: clock)

    def capabilities(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if count is None:
            raise HTTPException(503, {"message": "internal service details"})
        return {"online_nodes": count}

    monkeypatch.setattr(core_judge, "request", capabilities)
    with TestClient(app) as client:
        assert client.get(STATUS).json()["data"]["active_node_count"] == 4
        clock += public_judge_status.SUCCESS_TTL
        count = None
        response = client.get(STATUS)
        assert response.status_code == 503 and response.json() == UNAVAILABLE
        count = 0
        assert client.get(STATUS).json() == UNAVAILABLE and calls == 2
        clock += public_judge_status.FAILURE_TTL
        assert client.get(STATUS).json()["data"]["active_node_count"] == 0
        assert calls == 3


def test_overlapping_public_reads_share_one_core_request(monkeypatch):
    started, overlapping, release = Event(), Event(), Event()
    calls, reads = 0, 0
    read = public_judge_status.PublicJudgeStatus.read

    async def observe_read(self):
        nonlocal reads
        reads += 1
        if reads == 4:
            overlapping.set()
        return await read(self)

    def capabilities(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(3)
        return {"online_nodes": 3}

    monkeypatch.setattr(core_judge, "request", capabilities)
    monkeypatch.setattr(public_judge_status.PublicJudgeStatus, "read", observe_read)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(client.get, STATUS)
        assert started.wait(3)
        others = [pool.submit(client.get, STATUS) for _ in range(3)]
        assert overlapping.wait(3)
        release.set()
        responses = [future.result(timeout=3) for future in (first, *others)]
        assert calls == 1
        assert all(response.status_code == 200 and response.json() == first.result().json() for response in responses)
