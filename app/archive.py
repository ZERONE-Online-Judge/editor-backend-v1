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
import stat
import tempfile
import time
import zlib
from uuid import UUID

from sqlalchemy import func, select

from .admission import DISK_FLOOR, GIB
from .config import get_settings
from .db import Blob, Job, Problem, SessionLocal, WorkingCopy

LOG = logging.getLogger("editor.archive")
DAY = 86400
CHUNK = 1024**2
ACCESS_REFRESH = 60
# Leave time between handing a path to a reader and making it eligible.
READ_GRACE = 5 * ACCESS_REFRESH
CAPACITY_INTERVAL = 60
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


def read_archived_prefix(path, size):
    """Sample an immutable gzip blob. Full reads still go through materialize."""
    data = get_settings().data_dir
    relative = path.relative_to(data)
    if relative.parts != ("blobs", path.name[:2], path.name) or not DIGEST.fullmatch(path.name):
        raise ValueError("Invalid archive blob")
    root = archive_root(data)
    if root is None:
        raise FileNotFoundError(path)
    source, digest = _cold_file(root, relative)
    if source.is_symlink() or not source.is_file():
        raise OSError("Missing archive blob")
    sample = bytearray()
    try:
        with gzip.open(source, "rb") as stream:
            # read1 bounds decompressed output and can return a short block.
            while len(sample) < size:
                chunk = stream.read1(size - len(sample))
                if not chunk:
                    if hashlib.sha256(sample).hexdigest() != digest:
                        raise OSError("Archive blob digest mismatch")
                    break
                sample.extend(chunk)
    except (EOFError, zlib.error) as exc:
        raise OSError("Invalid compressed archive blob") from exc
    return bytes(sample)


def materialize(path):
    """Restore on first use. A recent access protects the returned path."""
    settings = get_settings()
    data = settings.data_dir
    if not (data / ".archive-uuid").exists():
        return path
    relative = path.relative_to(data)
    if ".." in relative.parts or relative.parts[0] not in {"blobs", "packages", "rendered"}:
        raise ArchiveError("Invalid archive path")
    # A cache hit must remain protected during a capacity sweep too.
    try:
        if path.stat().st_mtime > time.time() - ACCESS_REFRESH:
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


def record_access(project):
    """Coalesce editor reads without changing the document's modification time."""
    data = get_settings().data_dir
    if not (data / ".archive-uuid").is_file() or not re.fullmatch("[a-f0-9]{32}", project):
        return
    marker = data / ".project-use" / project
    try:
        try:
            if marker.stat().st_mtime > time.time() - ACCESS_REFRESH:
                return
        except FileNotFoundError:
            marker.parent.mkdir(mode=0o700, exist_ok=True)
        marker.touch(mode=0o600)
    except OSError:
        LOG.warning("Could not record Editor project access", exc_info=True)


def active_bytes(data, stopped):
    """Count allocated file blocks once, excluding scratch, imports and HDD."""
    def usage(folder):
        total = 0
        with os.scandir(folder) as entries:
            for entry in entries:
                if stopped():
                    break
                if entry.name.startswith((".write-", ".restore-")):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total += usage(entry.path)
                    else:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):
                            total += info.st_blocks * 512
                except FileNotFoundError:
                    continue
        return total

    return sum(usage(folder) for name in ("blobs", "packages", "rendered")
               if (folder := data / name).is_dir() and not folder.is_symlink())


def project_order(data, cutoff):
    with SessionLocal() as db:
        recent = dict(db.execute(select(Problem.id, Problem.updated_at)).all())
        for project, updated in db.execute(select(WorkingCopy.problem_id, func.max(WorkingCopy.updated_at))
                                           .group_by(WorkingCopy.problem_id)):
            recent[project] = max(recent[project], updated)
        for project, created, finished in db.execute(select(
                Job.problem_id, func.max(Job.created_at), func.max(Job.finished_at)).group_by(Job.problem_id)):
            recent[project] = max(recent[project], created, finished or 0)
        for project in db.scalars(select(Job.problem_id).where(Job.status.in_(["queued", "running"]))):
            recent.pop(project, None)
    directory = data / ".project-use"
    if directory.is_dir():
        for marker in directory.iterdir():
            if marker.name in recent:
                recent[marker.name] = max(recent[marker.name], marker.stat().st_mtime)
    return sorted((used, project) for project, used in recent.items() if used < cutoff)


def candidates(data, cutoff, stopped, project_id=None):
    order = project_order(data, cutoff)
    if project_id is not None:
        order = [(used, key) for used, key in order if key == project_id]
    if not order or stopped():
        return
    # Shared content only becomes eligible at its newest referencing project.
    # Queued and active projects are absent from the order and keep their share.
    with SessionLocal() as db:
        shared = dict(db.execute(select(Blob.sha256, func.count()).group_by(Blob.sha256)
                                 .having(func.count() > 1)).all())
    for offset in range(0, len(order), 32):
        if stopped():
            return
        batch = order[offset:offset + 32]
        assets = {project: [] for _, project in batch}
        # Do not keep a database connection while compressing files.
        with SessionLocal() as db:
            for project, digest, size in db.execute(select(Blob.problem_id, Blob.sha256, Blob.size)
                                                     .where(Blob.problem_id.in_(list(assets)))):
                if DIGEST.fullmatch(digest):
                    assets[project].append((Path("blobs", digest[:2], digest), digest, size))
            jobs = db.execute(select(Job.id, Job.problem_id, Job.kind)
                .where(Job.problem_id.in_(list(assets)), Job.kind.in_(["package", "render"]),
                       Job.status == "completed")).all()
            pending = set(db.scalars(select(Job.problem_id).where(
                Job.problem_id.in_(list(assets)), Job.status.in_(["queued", "running"]))))
        for ident, project, kind in jobs:
            if not re.fullmatch("[a-f0-9]{32}", ident):
                continue
            if kind == "package":
                assets[project].append((Path("packages", ident + ".zip"), None, None))
            elif kind == "render":
                for path in (data / "rendered" / ident).glob("*"):
                    if not path.is_symlink() and path.suffix in {".pdf", ".html"}:
                        assets[project].append((path.relative_to(data), None, None))
        for used, project in batch:
            if project in pending:
                continue
            marker = data / ".project-use" / project
            for relative, digest, size in assets[project]:
                if stopped():
                    return
                if marker.exists() and marker.stat().st_mtime >= cutoff:
                    break
                if relative.parts[0] == "blobs" and digest in shared:
                    shared[digest] -= 1
                    if shared[digest]:
                        continue
                yield used, project, relative, digest, size


def sweep(stopped, *, dry_run=False, idle=True, project_id=None):
    """Optionally archive one project, retaining all other projects' files."""
    if project_id is not None and not re.fullmatch("[a-f0-9]{32}", project_id):
        raise ValueError("Invalid archive project")
    settings = get_settings()
    data = settings.data_dir
    if not dry_run and archive_root(data) is None:
        raise ArchiveError("No dedicated Editor archive")
    now = time.time()
    idle_cutoff = now - settings.archive_idle_days * DAY
    limit = settings.active_file_limit_bytes
    # A cheap upper bound usually rules out a full walk of the blob tree.
    used = 0
    if project_id is None and getattr(shutil.disk_usage(data), "used", limit) >= limit:
        used = active_bytes(data, stopped)
    excess = max(0, used - limit)
    reclaimed = total = count = 0
    current = None
    cutoff = now - READ_GRACE if excess or project_id else idle_cutoff
    if (idle or excess or project_id) and not stopped():
        for last_use, project, relative, digest, size in candidates(data, cutoff, stopped, project_id):
            if stopped():
                break
            if project != current:
                current = project
                pressure = project_id is not None or reclaimed < excess
                if not pressure and (not idle or last_use >= idle_cutoff):
                    break
            eligible_before = cutoff if pressure else idle_cutoff
            hot = data / relative
            try:
                info = hot.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= eligible_before:
                continue
            maximum = settings.max_upload_bytes if relative.parts[0] == "blobs" else settings.max_archive_bytes
            if info.st_size > maximum:
                continue
            if relative.parts[0] == "packages":
                # Fetch only eligible ZIPs. PostgreSQL JSON operators reject
                # escaped NULs in unrelated historical compiler output.
                with SessionLocal() as db:
                    result = db.scalar(select(Job.result).where(Job.id == relative.stem))
                item = result.get("package") if isinstance(result, dict) else None
                if not isinstance(item, dict) or item.get("invalid"):
                    continue
                digest, size = item.get("sha256"), item.get("size")
            elif relative.parts[0] == "rendered":
                with hot.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                size = info.st_size
            if size != info.st_size or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
                continue
            if dry_run or evict(data, relative, eligible_before, digest, size):
                reclaimed += info.st_blocks * 512
                total += size
                count += 1
    return {"files": count, "bytes": total, "dry_run": dry_run,
            "excess_bytes": excess, "reclaimed_bytes": reclaimed,
            "remaining_excess_bytes": max(0, excess - reclaimed)}


def run(stop, drain, idle):
    check_at = idle_at = 0
    while not stop.wait(5):
        if drain.is_set() or time.monotonic() < check_at:
            continue
        idle.clear()
        try:
            from .trash_files import collect
            from . import judge_cache
            try:
                judge_cache.maintain(lambda: stop.is_set() or drain.is_set())
            except Exception:
                LOG.exception("Editor judge cache maintenance failed")
            data = get_settings().data_dir
            try:
                collect(data, lambda: stop.is_set() or drain.is_set())
            except Exception:
                LOG.exception("Editor trash maintenance failed")
            if not drain.is_set() and (data / ".archive-uuid").exists():
                daily = time.monotonic() >= idle_at
                result = sweep(lambda: stop.is_set() or drain.is_set(), idle=daily)
                if result["remaining_excess_bytes"]:
                    LOG.warning("Editor active files still above limit, retrying: %s", result)
                elif daily or result["files"]:
                    LOG.info("Archive sweep %s", result)
                if daily and not drain.is_set():
                    idle_at = time.monotonic() + DAY
        except Exception:
            LOG.exception("Editor archive maintenance failed")
        finally:
            check_at = time.monotonic() + CAPACITY_INTERVAL
            idle.set()


if __name__ == "__main__":
    print(sweep(lambda: False, dry_run=True))
