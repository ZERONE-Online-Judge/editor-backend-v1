"""Bounded, retryable cleanup by the worker with write access to both volumes."""
import logging
from pathlib import Path
import re

from sqlalchemy import func, select
from . import hdd_store
from . import archive
from .db import Blob, Job, Problem, SessionLocal, TrashFile, now

LOG = logging.getLogger("editor.trash")


def remove(data, cold, relative):
    with archive._lock(data, relative):
        path = (data if relative.parts[0] == ".project-use" else hdd_store.active(data)) / relative
        if path.resolve() != path:
            raise archive.ArchiveError("Unexpected trash symlink")
        if cold and relative.parts[0] != ".project-use":
            if (cold / relative).resolve() != cold / relative:
                raise archive.ArchiveError("Unexpected archive symlink")
            saved, _ = archive._cold_file(cold, relative)
            if saved:
                saved.unlink(missing_ok=True)
                if relative.parts[0] != "blobs":
                    saved.parent.rmdir()
        path.unlink(missing_ok=True)


def release(db, task, data, cold):
    key = task.key
    if task.kind == "blob" and archive.DIGEST.fullmatch(key):
        if db.get_bind().dialect.name == "postgresql":
            if not db.scalar(select(func.pg_try_advisory_xact_lock(int(key[:15], 16)))):
                return False
        if not db.scalar(select(Blob.problem_id).where(Blob.sha256 == key).limit(1)):
            remove(data, cold, Path("blobs", key[:2], key))
    elif re.fullmatch("[a-f0-9]{32}", key) and task.kind in {"render", "package", "marker"}:
        model = Problem if task.kind == "marker" else Job
        if db.scalar(select(model.id).where(model.id == key)):
            return True
        if task.kind == "marker":
            remove(data, cold, Path(".project-use", key))
        elif task.kind == "package":
            remove(data, cold, Path("packages", key + ".zip"))
        else:
            folder = Path("rendered", key)
            names = set()
            for root in (hdd_store.active(data), cold):
                if root and (root / folder).is_dir():
                    if (root / folder).resolve() != root / folder:
                        raise archive.ArchiveError("Unexpected render symlink")
                    names.update(p.name for p in (root / folder).iterdir() if p.suffix in {".pdf", ".html"})
            for name in names:
                remove(data, cold, folder / name)
    else:
        raise archive.ArchiveError("Unknown cleanup key")
    return True


def collect(data, stopped):
    with SessionLocal() as db:
        tasks = list(db.scalars(select(TrashFile.id).where(TrashFile.available_at <= now())
                                .order_by(TrashFile.available_at, TrashFile.id).limit(512)))
    if not tasks:
        return
    cold = archive.archive_root(data)
    if cold is None and (data / "archive").is_mount():
        raise archive.ArchiveError("Missing archive marker")
    for ident in tasks:
        if stopped():
            break
        with SessionLocal() as db, archive._snapshot_guard(data) as allowed:
            if not allowed:
                break
            row = db.get(TrashFile, ident, with_for_update=True)
            if row is None:
                continue
            try:
                done = release(db, row, data, cold)
            except (archive.ArchiveError, OSError):
                LOG.exception("File cleanup deferred for task %s", ident)
                done = False
            if done:
                db.delete(row)
            else:
                row.available_at = now() + 60
            db.commit()
