"""Immutable Editor artifacts. The DB and working documents stay on SSD.

A volume is provisioned once on the host. No API request chooses a device,
path, compression mode, or an eviction. The worker is the sole cold writer.
"""
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from uuid import UUID

from sqlalchemy import select, tuple_, union

from .admission import DISK_FLOOR, GIB
from .config import get_settings
from .db import Blob, Job, Problem, SessionLocal, WorkingCopy

LOG = logging.getLogger("editor.archive")
DAY = 86400
CHUNK = 1024**2
DIGEST = re.compile("[a-f0-9]{64}")


class ArchiveError(RuntimeError):
    pass


def archive_root(data):
    """A missing mount is never treated as free space on the system disk."""
    marker = data / ".archive-uuid"
    root = data / "archive"
    if not marker.is_file():
        return None
    expected = marker.read_text().strip()
    if (marker.is_symlink() or root.is_symlink() or not root.is_mount()
            or root.stat().st_dev == data.stat().st_dev or str(UUID(expected)) != expected
            or (root / ".editor-volume").is_symlink()
            or (root / ".editor-volume").read_text().strip() != expected):
        raise ArchiveError("Editor archive mount identity changed")
    return root


@contextmanager
def _lock(data, relative):
    # Bounded stripes also serialize API and worker restores across releases.
    locks = data / ".archive-locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    stripe = hashlib.sha256(str(relative).encode()).hexdigest()[:3]
    with (locks / stripe).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


@contextmanager
def _snapshot_guard(data):
    # The host backup takes an exclusive lock on this same directory inode.
    fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _install(tmp, path):
    os.replace(tmp, path)
    _sync(path.parent)


def _cold_file(root, relative, digest=None):
    if relative.parts[0] == "blobs":
        return root / relative.with_suffix(".gz"), relative.name
    # Preserve ZIP bytes exactly. Rendering outputs are compressed like blobs.
    suffix = ".zip" if relative.parts[0] == "packages" else ".gz"
    directory = root / relative
    if digest is None:
        matches = list(directory.glob("*" + suffix))
        if not matches:
            return None, None
        if len(matches) != 1 or not DIGEST.fullmatch(matches[0].stem):
            raise ArchiveError("Ambiguous archive artifact")
        digest = matches[0].stem
    return directory / (digest + suffix), digest


def _copy_checked(path, digest, limit, target=None):
    if path.is_symlink() or not path.is_file():
        raise ArchiveError("Missing archive file")
    checksum = hashlib.sha256()
    size = 0
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        while block := stream.read(CHUNK):
            size += len(block)
            if size > limit:
                raise ArchiveError("Archive file exceeds size limit")
            checksum.update(block)
            if target is not None:
                target.write(block)
    if checksum.hexdigest() != digest:
        raise ArchiveError("Archive SHA-256 mismatch")
    return size


def materialize(path):
    """Restore on first use. A recent access protects the returned path."""
    settings = get_settings()
    data = settings.data_dir
    if not (data / ".archive-uuid").exists():
        return path
    relative = path.relative_to(data)
    if ".." in relative.parts or relative.parts[0] not in {"blobs", "packages", "rendered"}:
        raise ArchiveError("Invalid archive path")
    # Recent objects cannot be evicted by the daily maintenance pass.
    try:
        if path.stat().st_mtime > time.time() - DAY:
            return path
    except FileNotFoundError:
        pass
    with _lock(data, relative):
        if path.is_file():
            path.touch()
            return path
        root = archive_root(data)
        if root is None:
            raise ArchiveError("Editor archive is offline")
        source, digest = _cold_file(root, relative)
        if source is None or not source.exists():
            return path
        limit = settings.max_upload_bytes if relative.parts[0] == "blobs" else settings.max_archive_bytes
        if shutil.disk_usage(data).free < DISK_FLOOR + limit:
            raise ArchiveError("Not enough free space to restore Editor artifact")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".restore-", delete=False) as handle:
            tmp = Path(handle.name)
            try:
                _copy_checked(source, digest, limit, handle)
                handle.flush()
                os.fsync(handle.fileno())
                _install(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        return path


def evict(data, relative, cutoff, digest, size):
    """Return bytes evicted. Failed copies always leave the hot file usable."""
    hot = data / relative
    if not DIGEST.fullmatch(digest) or ".." in relative.parts or relative.is_absolute():
        raise ArchiveError("Invalid archive candidate")
    with _snapshot_guard(data) as allowed:
        if not allowed:
            return 0
        with _lock(data, relative):
            if hot.is_symlink() or not hot.is_file():
                return 0
            stat = hot.stat()
            if stat.st_mtime >= cutoff or stat.st_size != size:
                return 0
            root = archive_root(data)
            if root is None:
                return 0
            cold, expected = _cold_file(root, relative, digest)
            if expected != digest:
                raise ArchiveError("Inconsistent artifact digest")
            if not cold.exists():
                if shutil.disk_usage(root).free < 2 * GIB + size:
                    raise ArchiveError("Archive disk is full")
                # Persist newly created ancestors before removing any hot copy.
                parent = root
                for part in cold.parent.relative_to(root).parts:
                    child = parent / part
                    if not child.exists():
                        child.mkdir(mode=0o700)
                        _sync(parent)
                    if child.is_symlink() or not child.is_dir():
                        raise ArchiveError("Invalid archive directory")
                    parent = child
                with tempfile.NamedTemporaryFile(dir=cold.parent, prefix=".write-", suffix=cold.suffix, delete=False) as handle:
                    tmp = Path(handle.name)
                    try:
                        with hot.open("rb") as source:
                            if cold.suffix == ".gz":
                                with gzip.GzipFile(filename="", fileobj=handle, mode="wb", compresslevel=3, mtime=0) as output:
                                    shutil.copyfileobj(source, output, CHUNK)
                            else:
                                shutil.copyfileobj(source, handle, CHUNK)
                        handle.flush()
                        os.fsync(handle.fileno())
                        _copy_checked(tmp, digest, size)
                        _install(tmp, cold)
                    finally:
                        tmp.unlink(missing_ok=True)
            else:
                _copy_checked(cold, digest, size)
            current = hot.stat()
            if (current.st_ino, current.st_mtime_ns, current.st_size) != (stat.st_ino, stat.st_mtime_ns, stat.st_size):
                return 0
            hot.unlink()
            _sync(hot.parent)
            return size


def candidates(data, cutoff):
    """Keep every shared blob referenced by any recent or queued project."""
    active = union(
        select(Problem.id).where(Problem.updated_at >= cutoff),
        select(WorkingCopy.problem_id).where(WorkingCopy.updated_at >= cutoff),
        select(Job.problem_id).where((Job.status.in_(["queued", "running"])) |
                                     (Job.created_at >= cutoff) | (Job.finished_at >= cutoff)),
    )
    with SessionLocal() as db:
        busy = set(db.scalars(active))
        protected = set(db.scalars(select(Blob.sha256).where(Blob.problem_id.in_(active))))
    # Keyset paging avoids holding a DB connection during disk I/O.
    cursor = ""
    while True:
        with SessionLocal() as db:
            rows = db.execute(select(Job.id, Job.problem_id, Job.kind, Job.result["package"])
                .where(Job.id > cursor, Job.kind.in_(["package", "render"]), Job.status == "completed")
                .order_by(Job.id).limit(250)).all()
        if not rows:
            break
        for ident, project, kind, artifact in rows:
            cursor = ident
            if project in busy or not re.fullmatch("[a-f0-9]{32}", ident):
                continue
            if kind == "package" and isinstance(artifact, dict) and not artifact.get("invalid"):
                yield Path("packages", ident + ".zip"), artifact.get("sha256", ""), artifact.get("size")
            elif kind == "render":
                for path in (data / "rendered" / ident).glob("*"):
                    if path.is_symlink() or path.suffix not in {".pdf", ".html"} or path.stat().st_mtime >= cutoff:
                        continue
                    with path.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    yield path.relative_to(data), digest, path.stat().st_size
    key = None
    while True:
        query = select(Blob.problem_id, Blob.sha256, Blob.size).order_by(Blob.problem_id, Blob.sha256)
        if key:
            query = query.where(tuple_(Blob.problem_id, Blob.sha256) > key)
        with SessionLocal() as db:
            rows = db.execute(query.limit(2000)).all()
        if not rows:
            return
        for project, digest, size in rows:
            key = project, digest
            if project not in busy and digest not in protected and DIGEST.fullmatch(digest):
                yield Path("blobs", digest[:2], digest), digest, size


def sweep(stopped, *, dry_run=False):
    settings = get_settings()
    data = settings.data_dir
    cutoff = time.time() - settings.archive_idle_days * DAY
    if not dry_run and archive_root(data) is None:
        raise ArchiveError("No dedicated Editor archive")
    total = count = 0
    counted = set()
    for relative, digest, size in candidates(data, cutoff):
        if stopped():
            break
        hot = data / relative
        try:
            stat = hot.stat()
        except FileNotFoundError:
            continue
        limit = settings.max_upload_bytes if relative.parts[0] == "blobs" else settings.max_archive_bytes
        if (stat.st_mtime >= cutoff or stat.st_size != size or hot.is_symlink() or size > limit
                or not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
            continue
        if dry_run:
            if relative in counted:
                continue
            counted.add(relative)
        if dry_run or evict(data, relative, cutoff, digest, size):
            total += size
            count += 1
    return {"files": count, "bytes": total, "dry_run": dry_run}


def run(stop, drain, idle):
    deadline = 0
    while not stop.wait(5):
        if drain.is_set() or time.monotonic() < deadline:
            continue
        if not (get_settings().data_dir / ".archive-uuid").exists():
            continue
        idle.clear()
        try:
            if not drain.is_set():
                LOG.info("Archive sweep %s", sweep(lambda: stop.is_set() or drain.is_set()))
                deadline = time.monotonic() + DAY
        except Exception:
            LOG.exception("Editor archive maintenance failed")
            deadline = time.monotonic() + 900
        finally:
            idle.set()


if __name__ == "__main__":
    print(sweep(lambda: False, dry_run=True))
