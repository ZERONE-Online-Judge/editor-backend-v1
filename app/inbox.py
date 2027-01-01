"""Verification events share the worker transaction, never the editor document."""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import case, delete, func, or_, select, update

from .config import get_settings
from .db import Access, Job, JobNotice, Problem, User, now, session_dependency
from .folder_access import visible_problem_ids
from .inbox_protocol import InboxRequest
from .problem_identity import problem_label, published_number

router = APIRouter()
TITLES = {"verify": "풀이 검증", "validator-tests": "입력 검증기 테스트",
          "checker-tests": "출력 검사기 테스트", "package": "패키지 생성", "stress": "스트레스 테스트"}
RETENTION = 30 * 86400


def record_completion(db, job, status, result):
    if status not in {"completed", "failed"} or job.kind not in TITLES or job.options.get("collection_batch"):
        return
    recipient = db.scalar(select(User.central_account_id).where(User.id == job.user_id))
    if recipient:
        outcome = "실패" if status == "failed" else "결과 확인 필요" if result.get("verified") is False else "완료"
        db.add(JobNotice(job_id=job.id, recipient=recipient, outcome=outcome))


def expire(db):
    db.execute(delete(JobNotice).where(JobNotice.created_at < now() - RETENTION))


@router.post("/api/internal/inbox", include_in_schema=False)
def inbox(query: InboxRequest, request: Request, db=Depends(session_dependency)):
    settings = get_settings()
    if settings.auth_mode != "sso" or not query.authenticated("editor", settings.sso_client_secret, request.headers):
        raise HTTPException(401)
    if query.action == "stats":
        raise HTTPException(400)
    uid = db.scalar(select(User.id).where(User.central_account_id == query.account_id))
    # Check live direct and inherited access without loading problem documents
    # or touching the project's archive activity marker.
    allowed = select(Job.id).join(Problem, Problem.id == Job.problem_id).where(
        Job.user_id == uid, Problem.deleted.is_(False),
        or_(Job.problem_id.in_(select(Access.problem_id).where(Access.user_id == uid)),
            Job.problem_id.in_(visible_problem_ids(db, uid))))
    filters = [JobNotice.recipient == query.account_id, JobNotice.created_at >= now() - RETENTION,
               JobNotice.deleted.is_(False), JobNotice.job_id.in_(allowed)]
    if query.action != "list":
        if query.action == "read-all":
            filters.extend([JobNotice.is_read.is_(False), JobNotice.created_at <= query.issued_at])
        else:
            filters.append(JobNotice.job_id == query.notification_id)
        values = {"is_read": query.action != "unread"}
        if query.action in {"dismiss", "delete"}:
            values["dismissed" if query.action == "dismiss" else "deleted"] = True
        count = db.execute(update(JobNotice).where(*filters).values(**values)
                           .execution_options(synchronize_session=False)).rowcount
        if not count and query.action != "read-all":
            raise HTTPException(404)
        db.commit()
        return {"updated_count": count}
    total, unread = db.execute(select(func.count(), func.count(case((JobNotice.is_read.is_(False), 1))))
                               .select_from(JobNotice).where(*filters)).one()
    rows = db.execute(select(JobNotice, Job.kind, Problem.id, Problem.slug,
                             Problem.document["info"]["name"].as_string(), published_number())
                      .join(Job, Job.id == JobNotice.job_id).join(Problem, Job.problem_id == Problem.id)
                      .where(*filters).order_by(JobNotice.created_at.desc(), JobNotice.job_id.desc())
                      .offset(query.offset).limit(query.limit)) if total else []
    return {"total_count": total, "unread_count": unread, "items": [
        {"id": notice.job_id, "type": "verification", "title": f"{TITLES[kind]} {notice.outcome}",
         "body": body, "problem_code": code, "href": f"/problems/{pid}/invocations?job={notice.job_id}",
         "created_at": notice.created_at * 1000, "read": notice.is_read, "dismissed": notice.dismissed}
        for notice, kind, pid, slug, name, number in rows
        for body, code in [problem_label(name, slug, number)]]}
