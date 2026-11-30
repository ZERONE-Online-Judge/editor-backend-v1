"""Anonymous, aggregate availability for the Editor judging guide."""

from asyncio import Lock
from datetime import datetime, timezone
from time import monotonic

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from . import core_judge
from .domain import fail


router = APIRouter()
SUCCESS_TTL = 15
FAILURE_TTL = 5


class PublicJudgeStatus:
    def __init__(self):
        self.lock = Lock()
        self.expires_at = 0.0
        self.sample = None

    async def read(self):
        # One refresh per API worker, without blocking the event loop or
        # making one Core request for each anonymous visitor.
        async with self.lock:
            if monotonic() < self.expires_at:
                return self.sample
            try:
                capabilities = await run_in_threadpool(core_judge.request, "GET", "/capabilities", timeout=3)
            except HTTPException:
                capabilities = None
            count = capabilities.get("online_nodes") if isinstance(capabilities, dict) else None
            if type(count) is int and count >= 0:
                self.sample = {"active_node_count": count, "updated_at": datetime.now(timezone.utc).isoformat()}
                self.expires_at = monotonic() + SUCCESS_TTL
            else:
                self.sample = None
                self.expires_at = monotonic() + FAILURE_TTL
            return self.sample


@router.get("/api/public/judge-status")
async def judge_status(request: Request):
    sample = await request.app.state.public_judge_status.read()
    if sample is None:
        fail("judge_status_unavailable", "채점 서버 연결 상태를 확인하지 못했습니다.", 503)
    return {"data": sample}
