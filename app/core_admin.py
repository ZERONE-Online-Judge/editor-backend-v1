"""Editor operations routed through the Core service master console."""

import hmac
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import admin_job_history, service_master
from .config import get_settings
from .db import Issue, Job, Problem, Publication, Revision, SharedWorkspace, User, WorkspaceInvitation, session_dependency


bearer = HTTPBearer(auto_error=False)


def require_core_admin(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    configured = get_settings().core_admin_token
    secret = configured.get_secret_value() if configured else ""
    if len(secret) < 32:
        raise HTTPException(503, "Core admin bridge is not configured")
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), secret.encode()):
        raise HTTPException(401, "Core admin credentials are required")


router = APIRouter(
    prefix="/api/internal/core-admin", include_in_schema=False,
    dependencies=[Depends(require_core_admin)],
)


def grouped(db, column, *conditions):
    return dict(db.execute(
        select(column, func.count()).where(*conditions).group_by(column).order_by(column)
    ).tuples().all())


def activity(db, timestamp, start, days, *conditions):
    # Epoch integers are UTC. Numeric day buckets also work across both
    # PostgreSQL and SQLite and avoid scanning individual records in Python.
    day = timestamp - timestamp % 86400
    start_epoch = int(start.timestamp())
    counts = dict(db.execute(
        select(day, func.count()).where(timestamp >= start_epoch, timestamp < start_epoch + days * 86400, *conditions)
        .group_by(day)
    ).tuples().all())
    return [
        {"date": (start.date() + timedelta(days=offset)).isoformat(),
         "count": counts.get(start_epoch + offset * 86400, 0)}
        for offset in range(days)
    ]


def count(db, table, *conditions):
    return db.scalar(select(func.count()).select_from(table).where(*conditions))


def utc_timestamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


@router.get("/overview")
def overview(db: Annotated[Session, Depends(session_dependency)], days: Annotated[int, Query(ge=1, le=31)] = 14):
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    active = Problem.deleted.is_(False)
    job_status = grouped(db, Job.status)
    issue_status = grouped(db, Issue.status)
    project_status = grouped(db, Problem.deleted)
    summary = {
        "projects": project_status.get(False, 0),
        "authors": db.scalar(select(func.count(func.distinct(Problem.owner_id))).where(active)),
        "accounts": count(db, User),
        "workspaces": count(db, SharedWorkspace),
        "revisions": count(db, Revision, Revision.number > 0),
        "jobs": sum(job_status.values()),
        "issues": sum(issue_status.values()),
        "contest_publications": count(db, Publication),
        "queued_jobs": job_status.get("queued", 0),
        "running_jobs": job_status.get("running", 0),
        "pending_invitations": count(db, WorkspaceInvitation, WorkspaceInvitation.status == "pending",
                                     WorkspaceInvitation.expires_at > int(now.timestamp())),
    }
    breakdowns = {
        "project_status": {"active": project_status.get(False, 0), "deleted": project_status.get(True, 0)},
        "job_status": job_status,
        "job_kind": grouped(db, Job.kind),
        "issue_status": issue_status,
        "issue_kind": grouped(db, Issue.kind),
    }
    series = {
        "projects": activity(db, Problem.created_at, start, days, active),
        "jobs": activity(db, Job.created_at, start, days),
        "revisions": activity(db, Revision.created_at, start, days, Revision.number > 0),
    }
    recent = {
        "jobs": [
            {"id": ident, "title": kind, "status": status, "at": utc_timestamp(at)}
            for ident, kind, status, at in db.execute(
                select(Job.id, Job.kind, Job.status, Job.created_at)
                .order_by(Job.created_at.desc(), Job.id.desc()).limit(12)
            )
        ],
    }
    return {"data": {"service": "editor", "generated_at": now.isoformat(), "window_days": days,
                     "summary": summary, "breakdowns": breakdowns, "series": series, "recent": recent}}


# Reuse the existing inventory and job-history projections. The dedicated
# internal bearer on this router authenticates Core's service-master relay.
router.add_api_route("/projects", service_master.list_problems, methods=["GET"])
router.add_api_route("/projects/{problem_id}", service_master.problem_detail, methods=["GET"])
router.add_api_route("/jobs", admin_job_history.list_jobs, methods=["GET"])
router.add_api_route("/jobs/{job_id}", admin_job_history.get_job, methods=["GET"])
