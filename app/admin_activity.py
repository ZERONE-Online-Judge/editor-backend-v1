"""Bounded activity metadata for the private Core directory and operations log."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from . import admin_job_history
from .db import Issue, Job, Problem, Publication, Revision, User, session_dependency
from .problem_identity import problem_label, published_number

router = APIRouter()
Db = Annotated[Session, Depends(session_dependency)]


class Account(BaseModel):
    account_id: UUID
    email: str = Field(max_length=254)


class Directory(BaseModel):
    accounts: list[Account] = Field(min_length=1, max_length=50)


def resolve(db, accounts):
    central = {str(item.account_id) for item in accounts}
    emails = {item.email.lower() for item in accounts}
    users = db.execute(select(User.id, User.central_account_id, func.lower(User.email)).where(
        or_(User.central_account_id.in_(central), func.lower(User.email).in_(emails))))
    exact, legacy = {}, {}
    for user_id, identity, email in users:
        if identity in central:
            exact[identity] = user_id
        # A reassigned or ambiguous legacy email must never match.
        legacy[email] = user_id if identity is None and email not in legacy else None
    return {str(a.account_id): exact.get(str(a.account_id), legacy.get(a.email.lower())) for a in accounts}


@router.post("/account-history")
def history(body: Directory, db: Db):
    ids = resolve(db, body.accounts)
    result = {account: {} for account in ids}
    for key, column, condition in (
        ("projects", Problem.owner_id, Problem.deleted.is_(False)),
        ("revisions", Revision.author_id, Revision.number > 0),
        ("jobs", Job.user_id, True),
        ("issues", Issue.author_id, True),
        ("publications", Publication.user_id, True),
    ):
        counts = dict(db.execute(select(column, func.count()).where(
            column.in_([uid for uid in ids.values() if uid]), condition).group_by(column)).tuples().all())
        for account, uid in ids.items():
            result[account][key] = counts.get(uid, 0)
    return {"data": result}


class LogRequest(BaseModel):
    account: Account | None = None
    kind: Literal["operation", "execution", "all"] = "all"
    titles: bool = False
    offset: int = Field(default=0, ge=0, le=1000000)
    limit: int = Field(default=25, ge=1, le=100)


@router.post("/activity")
def activity(body: LogRequest, db: Db):
    uid = None
    if body.account:
        uid = resolve(db, [body.account])[str(body.account.account_id)]
        if uid is None:
            return {"data": {"items": [], "more": False}}

    def events(source, actor, project, ident, action, status="", kind="operation", condition=True):
        query = select(
            actor.label("actor"), project.label("project"), cast(ident, String).label("ref"),
            literal(action).label("action"), literal(kind).label("kind"),
            (literal(status) if isinstance(status, str) else status).label("status"),
            source.created_at.label("at"),
        ).where(condition)
        return query.where(actor == uid) if uid is not None else query

    sources = []
    if body.kind != "execution":
        sources.extend([
            events(Problem, Problem.owner_id, Problem.id, Problem.id, "project_created"),
            events(Revision, Revision.author_id, Revision.problem_id, Revision.number, "revision_saved",
                   condition=Revision.number > 0),
            events(Issue, Issue.author_id, Issue.problem_id, Issue.id, "issue_created", Issue.status),
            events(Publication, Publication.user_id, Publication.problem_id, Publication.operation_id, "contest_published"),
        ])
    if body.kind != "operation":
        sources.append(events(Job, Job.user_id, Job.problem_id, Job.id, "job_started",
                              Job.kind + literal(" · ") + Job.status, "execution"))
    log = union_all(*sources).subquery()
    title = Problem.document["info"]["name"].as_string() if body.titles else literal(None)
    identity = [Problem.slug, published_number()] if body.titles else [literal("").label("slug"),
                                                                      literal(None).label("published_number")]
    rows = db.execute(select(log, User.central_account_id, title.label("title"), *identity)
                      .join(User, User.id == log.c.actor).join(Problem, Problem.id == log.c.project)
                      .order_by(log.c.at.desc(), log.c.action, log.c.project, log.c.ref)
                      .offset(body.offset).limit(body.limit + 1)).all()
    return {"data": {"more": len(rows) > body.limit, "items": [
        {"id": f"{row.action}-{row.project}-{row.ref}", "kind": row.kind, "action": row.action,
         "actor": row.central_account_id, "occurred_at": row.at,
         **({"problem_code": code} if code else {}),
         "context": " · ".join(filter(None, [label if body.titles else None,
                                               f"#{row.ref}" if row.action == "revision_saved" else None, row.status]))}
        for row in rows[:body.limit]
        for label, code in [problem_label(admin_job_history.safe_text(row.title, 120), row.slug, row.published_number)]
    ]}}
