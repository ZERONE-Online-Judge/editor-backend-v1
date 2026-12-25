import copy
import logging
import os
import signal
import threading
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import delete, func, select, text, update
from . import inbox
from .admission import can_start
from .config import get_settings
from .db import Access, Base, Job, LoginCode, LoginSession, RateLimit, SessionLocal, User, engine, now, uid
from .pipeline import Pipeline
from .folder_access import effective_access
from .job_errors import failure_result
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST

logger = logging.getLogger("editor.worker")
stop_event = threading.Event()
drain_event = threading.Event()
DRAIN_MARKER = Path("/tmp/editor-worker-drained")
READY_MARKER = Path("/tmp/editor-worker-ready")
# Activation intent survives an automatic restart of the same container.
# Recreating a candidate container deliberately starts with a fresh layer.
ACTIVATED_MARKER = Path("/tmp/editor-worker-activated")


class Cancelled(RuntimeError):
    pass


def claim_job():
    with SessionLocal() as db:
        # Within each priority class give the next slot to an account
        # using fewer slots. A single account can use all idle capacity.
        running = (select(Job.user_id, func.count().label("slots"))
                   .where(Job.status == "running").group_by(Job.user_id).subquery())
        row = db.scalar(select(Job).outerjoin(running, running.c.user_id == Job.user_id)
            .where(Job.status == "queued",
            Job.options["catalog_id"].as_string() == CATALOG_ID,
            Job.options["catalog_digest"].as_string() == CATALOG_DIGEST)
            .order_by(Job.options["collection_batch"].as_boolean().is_(True),
                      func.coalesce(running.c.slots, 0), Job.created_at, Job.id)
            .limit(1).with_for_update(of=Job, skip_locked=True))
        if not row:
            return None
        lease = uid()
        updated = db.execute(update(Job).where(Job.id == row.id, Job.status == "queued").values(status="running", lease=lease, started_at=now(), heartbeat_at=now()))
        if not updated.rowcount:
            db.rollback()
            return None
        db.commit()
        db.refresh(row)
        return row


def process_job(job):
    latest = {"summary": "검증 워커가 작업을 시작했습니다.", "progress": 0}
    finished = threading.Event()
    lock = threading.Lock()
    def check():
        with SessionLocal() as db:
            state = db.execute(select(Job.status, Job.lease).where(Job.id == job.id)).first()
            if stop_event.is_set() or not state or state.status != "running" or state.lease != job.lease:
                raise Cancelled("작업이 취소되거나 워커가 중지되었습니다.")
            access = effective_access(db, job.problem_id, job.user_id)
            from .permissions import job_allowed
            if not access or not job_allowed(access, job):
                raise Cancelled("문제 실행 권한이 해제되었습니다.")
        if now() - job.started_at > get_settings().job_timeout_seconds:
            raise RuntimeError("작업 실행 한도에 도달했습니다.")
    def publish(result):
        nonlocal latest
        with lock:
            latest = copy.deepcopy(result)
    def heartbeat():
        while not finished.wait(3):
            with lock:
                value = copy.deepcopy(latest)
            with SessionLocal() as db:
                db.execute(update(Job).where(Job.id == job.id, Job.status == "running", Job.lease == job.lease).values(heartbeat_at=now(), result=value))
                db.commit()
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    status = "completed"
    pipeline = None
    try:
        if job.kind == "package" and not job.options.get("verify", True):
            from .package_export import export_package
            latest = export_package(job, publish, check)
        else:
            pipeline = Pipeline(job, publish, check)
            latest = pipeline.run()
    except Cancelled as error:
        status = "cancelled"
        latest = copy.deepcopy(getattr(pipeline, "result", latest))
        latest = {**latest, "summary": str(error)}
    except Exception as error:
        status = "failed"
        latest = copy.deepcopy(getattr(pipeline, "result", latest))
        latest = {**latest, **failure_result(error)}
        logger.exception("Editor job %s failed", job.id)
    finally:
        finished.set()
        thread.join(timeout=5)
    with SessionLocal() as db:
        updated = db.execute(update(Job).where(Job.id == job.id, Job.status == "running", Job.lease == job.lease).values(status=status, result=latest, heartbeat_at=now(), finished_at=now()))
        if updated.rowcount:
            inbox.record_completion(db, job, status, latest)
        else:
            # A cancellation request has already changed status. Preserve the
            # same worker's final evidence without undoing that cancellation.
            db.execute(update(Job).where(Job.id == job.id, Job.status == "cancelled", Job.lease == job.lease)
                       .values(result=latest, heartbeat_at=now()))
        db.commit()
        from .prepared_results import is_check_only
        if updated.rowcount and status == "completed" and job.kind == "prepare" and job.options.get("auto_apply") and not is_check_only(job):
            from fastapi import HTTPException
            from .prepared_results import apply_prepared_results
            row = db.get(Job, job.id)
            try:
                apply_prepared_results(db, row, db.get(User, job.user_id), job.workspace_version)
                outcome = {"status": "applied"}
            except HTTPException as error:
                db.rollback()
                outcome = {"status": "blocked", **error.detail}
            except Exception:
                db.rollback()
                logger.exception("Auto-apply failed for Editor job %s", job.id)
                outcome = {"status": "blocked", "message": "자동 반영에 실패했습니다. 결과를 확인한 뒤 직접 반영하세요."}
            db.execute(update(Job).where(Job.id == job.id, Job.status == "completed", Job.lease == job.lease)
                       .values(result={**latest, "auto_apply": outcome}))
            db.commit()


def maintenance():
    from .workspace_cleanup import recover
    workspace_recovery = recover(get_settings().work_dir)
    with SessionLocal() as db:
        from .access_mail import cleanup
        cleanup(db)
        inbox.expire(db)
        from .preparation_cache import expire_entries
        expire_entries(db)
        db.execute(update(Job).where(Job.status == "running", Job.heartbeat_at < now() - 120,
            Job.options["catalog_id"].as_string() == CATALOG_ID,
            Job.options["catalog_digest"].as_string() == CATALOG_DIGEST)
            .values(status="failed", result={"summary": "검증 워커와의 연결이 중단되었습니다. 작업을 다시 요청하세요."}, finished_at=now()))
        db.execute(delete(LoginSession).where(LoginSession.expires_at < now()))
        db.execute(delete(LoginCode).where(LoginCode.expires_at < now() - 3600))
        db.execute(delete(RateLimit).where(RateLimit.started_at < now() - 86400))
        db.commit()
    return not (workspace_recovery["failed"] or workspace_recovery["invalid"])


def main():
    logging.basicConfig(level=logging.INFO)
    DRAIN_MARKER.unlink(missing_ok=True)
    READY_MARKER.unlink(missing_ok=True)
    if os.environ.get("EDITOR_WORKER_START_DRAINED") == "1" and not ACTIVATED_MARKER.is_file():
        drain_event.set()
    if get_settings().env != "production":
        Base.metadata.create_all(engine)
    for sig in [signal.SIGTERM, signal.SIGINT]:
        signal.signal(sig, lambda *_: stop_event.set())
    signal.signal(signal.SIGUSR1, lambda *_: drain_event.set())
    def resume(*_):
        ACTIVATED_MARKER.touch()
        drain_event.clear()
        DRAIN_MARKER.unlink(missing_ok=True)
    signal.signal(signal.SIGUSR2, resume)
    if get_settings().preparation_enabled:
        from .preparation_rpc import request
        request(lambda: None)
    # A candidate worker can prove connectivity without performing cleanup or
    # claiming durable work before its deployment becomes active.
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    from .access_mail import run as run_access_mail
    # Mail delivery has its own thread and never consumes a judging worker slot.
    mail_idle = threading.Event()
    mail_idle.set()
    mail_thread = threading.Thread(target=run_access_mail, args=(stop_event, drain_event, mail_idle), daemon=True)
    mail_thread.start()
    from .folder_package_exports import coordinator_idle, run_coordinator
    export_thread = threading.Thread(target=run_coordinator, args=(stop_event, drain_event), daemon=True)
    export_thread.start()
    from .prepared_judging import run as run_prepared
    prepared_idle=threading.Event();prepared_idle.set()
    prepared_thread=threading.Thread(target=run_prepared,args=(stop_event,drain_event,prepared_idle),daemon=True)
    prepared_thread.start()
    archive_idle = threading.Event()
    archive_idle.set()
    archive_thread = None
    if (get_settings().data_dir / ".archive-uuid").exists() or (get_settings().data_dir / "archive").is_mount():
        from .archive import archive_root, run as run_archive
        archive_root(get_settings().data_dir)
        archive_thread = threading.Thread(target=run_archive, args=(stop_event, drain_event, archive_idle),
                                          name="editor-archive", daemon=True)
        archive_thread.start()
    try:
        with ThreadPoolExecutor(max_workers=get_settings().worker_concurrency) as pool:
            futures = set()
            last_maintenance = None
            workspace_ready = True
            while not stop_event.is_set():
                futures = {f for f in futures if not f.done()}
                if drain_event.is_set() and not futures and coordinator_idle.is_set() and mail_idle.is_set() and prepared_idle.is_set() and archive_idle.is_set():
                    DRAIN_MARKER.touch()
                # A resume signal can interrupt the preceding touch. Never leave
                # a stale drained marker on an active worker.
                if not drain_event.is_set():
                    DRAIN_MARKER.unlink(missing_ok=True)
                    if last_maintenance is None or time.monotonic() - last_maintenance > 30:
                        workspace_ready = maintenance() is not False
                        last_maintenance = time.monotonic()
                if not drain_event.is_set() and not workspace_ready:
                    READY_MARKER.unlink(missing_ok=True)
                    stop_event.wait(0.5)
                    continue
                READY_MARKER.touch()
                if (not drain_event.is_set() and len(futures) < get_settings().worker_concurrency
                        and can_start(get_settings(), len(futures))):
                    row = claim_job()
                    if row:
                        futures.add(pool.submit(process_job, row))
                        continue
                stop_event.wait(0.5)
    finally:
        stop_event.set()
        mail_thread.join(timeout=20)
        export_thread.join(timeout=5)
        prepared_thread.join(timeout=5)
        if archive_thread:
            archive_thread.join(timeout=30)
        READY_MARKER.unlink(missing_ok=True)
        DRAIN_MARKER.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
