"""Read-only preparation telemetry for the Core admin bridge."""
import time
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select

from . import preparation_monitor
from .db import Job, Problem
from .problem_identity import published_number


class Incident(BaseModel):
    start: int
    end: int | None
    cause: Literal["cleanup", "rpc", "heartbeat"]
    attempts: int = Field(ge=0, le=3)


class Operation(BaseModel):
    slot: int = Field(ge=1, le=64)
    role: Literal["compile", "package-build", "generator", "validator", "checker", "render"]
    stage: Literal["memory", "receiving", "running", "sending"]
    queued: int
    started: int
    build: bool


class Health(BaseModel):
    at: int
    state: Literal["healthy", "checking", "draining", "blocked", "unreachable"]
    slots: int = Field(ge=1, le=64)
    limit: int = Field(ge=0, le=64)
    builds: int = Field(ge=1, le=64)
    waiting: int = Field(ge=0)
    building: int = Field(ge=0, le=64)
    active: list[Operation] = Field(max_length=64)
    events: list[Incident] = Field(max_length=preparation_monitor.MAX_HISTORY)


def health(now):
    path = preparation_monitor.STATUS
    try:
        with path.open("rb") as fp:
            state = Health.model_validate_json(fp.read(65537))
    except (OSError, ValidationError):
        return {"state": "unknown", "at": None, "events": []}
    if not -5 <= now - state.at <= preparation_monitor.STALE:
        return {"state": "stale", "at": state.at, "events": [e.model_dump() for e in state.events]}
    return state.model_dump()


def clean_job(row):
    result = dict(row)
    # Select only aggregate counters. Test data, credentials and individual
    # verdicts are never read by this endpoint.
    for key in ("current", "total", "progress"):
        value = result[key]
        result[key] = int(value) if type(value) in (int, float) and 0 <= value <= 2**53 else 0
    result["progress"] = min(100, result["progress"])
    if result["phase"] not in {"preparing", "judging", "complete"}:
        result["phase"] = None
    return result


def overview(db, compact=False):
    now = int(time.time())
    controller = health(now)
    if compact:
        controller.pop("active", None)
        controller["events"] = controller["events"][:1]
        return {"now": now, "controller": controller}
    state = Job.result["verification_progress"]
    tasks = {}
    for status in ("running", "queued"):
        total = db.scalar(select(func.count()).select_from(Job).where(Job.status == status))
        query = (select(Job.id, Job.kind, Problem.slug, Job.status, Job.started_at, Job.created_at,
                        Problem.document["info"]["name"].as_string().label("problem_name"), published_number(),
                        Job.heartbeat_at, Job.result["progress"].label("progress"),
                        state["phase"].label("phase"), state["current"].label("current"),
                        state["total"].label("total"))
                 .join(Problem, Problem.id == Job.problem_id).where(Job.status == status)
                 .order_by(Job.created_at, Job.id).limit(64))
        tasks[status] = {"count": total, "items": [clean_job(row) for row in db.execute(query).mappings()]}
    return {"now": now, "controller": controller, **tasks}
