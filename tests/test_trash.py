import gzip

from sqlalchemy import select, update

from app.db import (Blob, Collection, Job, JobNotice, Problem, Publication, SessionLocal, TrashFile)
from app.storage import put_blob, blob_path
from app.trash_files import collect
from test_archive import data, tier

PREVIEW = "/api/problems/trash/preview"
PURGE = "/api/problems/trash/purge"


def trash(owner, ident):
    assert owner.patch(f"/api/problems/{ident}/deleted", json={"deleted": True}).is_success


def create(owner, slug):
    return owner.post("/api/problems", json={"name": slug, "slug": slug}).json()["id"]


def job(db, pid, status="completed"):
    p = db.get(Problem, pid)
    row = Job(problem_id=pid, user_id=p.owner_id, kind="package", status=status, document=p.document,
              document_hash="0"*64, workspace_version=0, revision=0)
    db.add(row)
    db.flush()
    return row


def test_confirm_exact_trash_and_scope(owner, problem, clients):
    other = clients("outsider")
    assert owner.post(PREVIEW, json={}).status_code == 422
    assert owner.post(PREVIEW, json={"ids":[problem]}).status_code == 409
    trash(owner, problem)
    assert other.post(PREVIEW, json={"ids":[problem]}).status_code == 409
    assert other.post(PREVIEW, json={"ids":None}).json()["count"] == 0
    plan = owner.post(PREVIEW, json={"ids":None}).json()
    second = create(owner, "second")
    trash(owner, second)
    assert owner.post(PURGE, json={"ids":None, "snapshot": plan["snapshot"]}).status_code == 409
    assert owner.post(PURGE, json={"ids":[problem], "snapshot": plan["snapshot"]}).status_code == 409
    plan = owner.post(PREVIEW, json={"ids":[problem]}).json()
    assert other.post(PURGE, json={"ids":[problem], "snapshot": plan["snapshot"]}).status_code == 409
    assert owner.patch(f"/api/problems/{problem}/deleted", json={"deleted": False}).is_success
    assert owner.post(PURGE, json={"ids":[problem], "snapshot": plan["snapshot"]}).status_code == 409
    assert owner.get(f"/api/problems/{problem}").is_success


def test_empty_skips_active_and_transferred(owner, problem):
    active, published = create(owner,"active"), create(owner,"sent")
    for pid in (problem, active, published):
        trash(owner, pid)
    with SessionLocal() as db:
        sent = job(db, published)
        db.add(Publication(operation_id="op", job_id=sent.id, user_id=sent.user_id, problem_id=published,
                           contest_id="contest", division_id="div", problem_code="A"))
        job(db, active, "queued")
        db.commit()
    plan = owner.post(PREVIEW, json={"ids":None}).json()
    assert (plan["count"], plan["published"], plan["busy"]) == (1,1,1)
    assert owner.post(PURGE, json={"ids":None, "snapshot": plan["snapshot"]}).json()=={"deleted":1}
    assert {item['id'] for item in owner.get('/api/problems?deleted=true').json()} == {active,published}


def test_selected_removal_keeps_shared_and_new_references(owner, problem, tier):
    hot, cold = tier
    second, live = create(owner, "second"), create(owner, "live")
    with SessionLocal() as db:
        row = job(db, problem)
        db.add(JobNotice(job_id=row.id, recipient="admin", outcome="completed"))
        db.add(Collection(owner_id=row.user_id,title="Example",problem_ids=[problem,live]))
        private = put_blob(db, problem, b"private")["sha256"]
        shared = put_blob(db, problem, b"shared")["sha256"]
        reused = put_blob(db, second, b"reused")["sha256"]
        put_blob(db, live, b"shared")
        db.commit()
    package = hot / "packages" / (row.id + ".zip")
    package.parent.mkdir()
    package.write_bytes(b"z")
    def saved(digest):
        return cold / "blobs" / digest[:2] / (digest+".gz")
    for digest in (private,shared):
        saved(digest).parent.mkdir(parents=True,exist_ok=True)
        saved(digest).write_bytes(gzip.compress(blob_path(digest).read_bytes()))
    for pid in (problem, second):
        trash(owner, pid)
    ids = [problem, second]
    plan = owner.post(PREVIEW, json={"ids":ids}).json()
    assert owner.post(PURGE, json={"ids":ids,"snapshot":plan["snapshot"]}).json()=={"deleted":2}
    assert create(owner,"a-plus-b") not in ids
    collect(hot, lambda: False)
    assert package.exists()
    with SessionLocal() as db:
        assert db.get(JobNotice,row.id) is None
        assert db.scalar(select(Collection)).problem_ids == [live]
        assert db.get(Blob,(problem,private)) is None
        put_blob(db, live,b"reused")
        db.execute(update(TrashFile).values(available_at=0))
        db.commit()
    collect(hot,lambda:False)
    assert not package.exists() and not saved(private).exists() and not blob_path(private).exists()
    assert saved(shared).exists() and blob_path(shared).read_bytes()==b"shared"
    assert blob_path(reused).read_bytes()==b"reused"
    with SessionLocal() as db:
        assert db.scalar(select(TrashFile)) is None


def test_cleanup_waits_for_worker_activation_and_snapshot(owner, problem, data, monkeypatch):
    import fcntl
    import os
    import threading
    from app import archive

    trash(owner, problem)
    plan = owner.post(PREVIEW, json={"ids": None}).json()
    owner.post(PURGE, json={"ids": None, "snapshot": plan["snapshot"]}).raise_for_status()
    with SessionLocal() as db:
        db.execute(update(TrashFile).values(available_at=0))
        db.commit()
    def tick(drained):
        stop, drain, idle = (threading.Event() for _ in range(3))
        if drained:
            drain.set()
        ticks = iter((False, True))
        monkeypatch.setattr(stop, "wait", lambda timeout: next(ticks))
        archive.run(stop, drain, idle)
        with SessionLocal() as db:
            return db.scalar(select(TrashFile)) is not None
    assert tick(True)
    fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert tick(False)
    finally:
        os.close(fd)
    assert not tick(False)
