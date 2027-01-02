"""Editor-owned, content-addressed judge inputs. Never store submission source here."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from . import hdd_store
from . import archive
from .admission import DISK_FLOOR
from .config import get_settings
from .judge_catalog import CATALOG_DIGEST
from .prepared_protocol import BUNDLE_FORMAT, HASH, MAX_MEMBER, canonical, identity

router = APIRouter()
CHUNK = 1024**2
DAY = 86400
LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS bundles (
  cache_key TEXT PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, size INTEGER NOT NULL,
  tier TEXT NOT NULL CHECK(tier IN ('ssd','hdd')), project TEXT NOT NULL,
  used INTEGER NOT NULL, sizes TEXT NOT NULL, title TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS age ON bundles(tier, used);
CREATE TABLE IF NOT EXISTS pins (
  operation TEXT PRIMARY KEY, cache_key TEXT NOT NULL, expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pins_key ON pins(cache_key, expires);
"""


def root(tier):
    data = get_settings().data_dir
    if preferred() == "hdd":
        if tier != "hdd":
            raise OSError("SSD cache disabled")
        return hdd_store.active(data).parent / "judge-cache"
    base = data if tier == "ssd" else archive.archive_root(data)
    return base / "judge-cache" if base else None


def preferred():
    return "hdd" if hdd_store.enabled(get_settings().data_dir) else "ssd"


@contextmanager
def index():
    directory = root(preferred())
    if directory is None:
        raise OSError("Editor HDD unavailable")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "index.sqlite3", timeout=30)
    db.row_factory = sqlite3.Row
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + "PRAGMA user_version=1;")
        with db:
            yield db
    finally:
        db.close()


def path_for(row):
    directory = root(row["tier"])
    if directory is None:
        raise OSError("Editor cache volume unavailable")
    return directory / (row["sha256"] + ".zip")


def capacity(db, tier):
    used = db.execute("SELECT COALESCE(SUM(size),0) FROM bundles WHERE tier=?", (tier,)).fetchone()[0]
    if tier == "ssd" and preferred() == "hdd":
        return {"used": 0, "limit": 0}
    if tier == preferred():
        for path in root(tier).glob("*.task"):
            try:
                used += path.stat().st_size
            except FileNotFoundError:
                pass
    return {
        "used": used,
        "limit": getattr(get_settings(), "judge_cache_" + tier + "_bytes"),
    }


def write_bundle(path, blobs, sizes):
    manifest = {"format": BUNDLE_FORMAT, "catalog_digest": CATALOG_DIGEST,
                "files": sorted(sizes), "sizes": sizes}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as output:
        output.writestr(zipfile.ZipInfo("manifest.json"), canonical(manifest))
        for sha in manifest["files"]:
            item = zipfile.ZipInfo("blobs/" + sha)
            item.external_attr = (stat.S_IFREG | 0o600) << 16
            digest = hashlib.sha256()
            with blobs[sha].open("rb") as source, output.open(item, "w", force_zip64=True) as dest:
                while block := source.read(CHUNK):
                    dest.write(block)
                    digest.update(block)
            if item.file_size != sizes[sha] or digest.hexdigest() != sha:
                raise ValueError("Editor bundle input changed")


def candidates(db, tier, now, cutoff=None, limit=-1):
    return db.execute("""SELECT cache_key,sha256,size,tier FROM bundles
        WHERE tier=? AND used<=? AND NOT EXISTS
        (SELECT 1 FROM pins WHERE pins.cache_key=bundles.cache_key AND expires>?)
        ORDER BY used,cache_key LIMIT ?""", (tier, now if cutoff is None else cutoff, now, limit)).fetchall()


def remove(db, row):
    path_for(row).unlink(missing_ok=True)
    db.execute("DELETE FROM bundles WHERE cache_key=?", (row["cache_key"],))
    db.commit()


def move(db, row, tier, now):
    directory = root(tier)
    if directory is None or not reserve(db, tier, row["size"], now, evict=tier == "hdd"):
        return False
    old = path_for(row)
    new = directory / old.name
    temporary = new.with_suffix(".moving")
    try:
        with old.open("rb") as source, temporary.open("wb") as dest:
            shutil.copyfileobj(source, dest, CHUNK)
        with temporary.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != row["sha256"]:
                raise ValueError("Editor cache copy checksum differs")
        os.replace(temporary, new)
        db.execute("UPDATE bundles SET tier=? WHERE cache_key=?", (tier, row["cache_key"]))
        db.commit()
        old.unlink(missing_ok=True)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def reserve(db, tier, size, now, *, evict=True):
    directory = root(tier)
    if directory is None:
        return False
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    budget = capacity(db, tier)
    if size > budget["limit"]:
        return False
    def available():
        usage = shutil.disk_usage(directory)
        if preferred() == "hdd":
            return hdd_store.remaining(usage)
        return usage.free - DISK_FLOOR
    needed = max(budget["used"] + size - budget["limit"], size - available())
    if needed > 0 and evict:
        for row in candidates(db, tier, now):
            if tier == "hdd" or not move(db, row, "hdd", now):
                remove(db, row)
            needed -= row["size"]
            if needed <= 0:
                break
    return needed <= 0 and available() >= size


def prepare(manifest, blobs, title=""):
    """Build once per distinct set, regardless of solution, order and job ID."""
    files = {c[k] for c in manifest["testcases"] for k in ("input_sha", "answer_sha")}
    files.update(r["sha256"] for r in manifest["resources"])
    sizes = {sha: blobs[sha].stat().st_size for sha in sorted(files)}
    if any(not HASH.fullmatch(sha) or size > MAX_MEMBER for sha, size in sizes.items()):
        raise ValueError("Invalid Editor bundle member")
    key = identity([BUNDLE_FORMAT, CATALOG_DIGEST, sizes])
    settings = get_settings()
    # A single bounded writer protects physical capacity across worker restarts.
    # API reads use WAL and never wait for the archive copy.
    title = (title or "")[:120]
    with archive._lock(settings.data_dir, "judge-cache-writer"), hdd_store.writer(settings.data_dir), index() as db:
        now = int(time.time())
        row = db.execute("SELECT * FROM bundles WHERE cache_key=?", (key,)).fetchone()
        if row:
            existing = path_for(row)
            if not existing.is_file() or existing.stat().st_size != row["size"]:
                remove(db, row)
                row = None
        if row:
            if row["tier"] == "hdd" and preferred() == "ssd":
                move(db, row, "ssd", now)
            checksum, size = row["sha256"], row["size"]
            db.execute("UPDATE bundles SET used=?,project=?,title=? WHERE cache_key=?",
                       (now, manifest["project_id"], title, key))
        else:
            upper = sum(sizes.values()) + 4096 + len(sizes) * 512
            for tier in (("hdd",) if preferred() == "hdd" else ("ssd", "hdd")):
                if reserve(db, tier, upper, now):
                    break
            else:
                raise OSError("Editor judge cache has no free capacity")
            directory = root(tier)
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".building", delete=False) as handle:
                temporary = Path(handle.name)
            try:
                write_bundle(temporary, blobs, sizes)
                size = temporary.stat().st_size
                if size > upper:
                    raise ValueError("Editor bundle exceeds reservation")
                with temporary.open("rb") as stream:
                    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                os.replace(temporary, directory / (checksum + ".zip"))
                db.execute("INSERT INTO bundles VALUES(?,?,?,?,?,?,?,?)",
                           (key, checksum, size, tier, manifest["project_id"], now, canonical(sizes), title))
            finally:
                temporary.unlink(missing_ok=True)
        db.execute("INSERT OR REPLACE INTO pins VALUES(?,?,?)",
                   (manifest["operation_id"], key, now + settings.job_timeout_seconds + 3600))
    return {"sha256": checksum, "size": size, "sizes": sizes}


def publish_task(path, checksum):
    """Tool/stress payloads contain a unique operation ID. Never archive them."""
    if not HASH.fullmatch(checksum):
        raise ValueError("Invalid task checksum")
    folder = root(preferred())
    target = folder / (checksum + ".task")
    data = get_settings().data_dir
    with archive._lock(data, "judge-cache-writer"), hdd_store.writer(data), index() as db:
        if target.is_file():
            target.touch()
            return
        size = path.stat().st_size
        if not reserve(db, preferred(), size, int(time.time())):
            raise OSError("Editor judge cache has no free capacity")
        with tempfile.NamedTemporaryFile(dir=folder, suffix=".building", delete=False) as handle:
            temporary = Path(handle.name)
            try:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, handle, CHUNK)
                handle.flush()
                handle.seek(0)
                if hashlib.file_digest(handle, "sha256").hexdigest() != checksum:
                    raise ValueError("Task checksum differs")
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)


def release_task(checksum):
    if get_settings().judge_cache_enabled and HASH.fullmatch(checksum):
        try:
            (root(preferred()) / (checksum + ".task")).unlink(missing_ok=True)
        except OSError:
            LOG.exception("Editor task will expire automatically")


def release(operation):
    try:
        with index() as db:
            db.execute("DELETE FROM pins WHERE operation=?", (operation,))
    except (OSError, sqlite3.Error):
        LOG.exception("Editor bundle pin will expire automatically")


def maintain(stopped):
    if not get_settings().judge_cache_enabled:
        return
    data = get_settings().data_dir
    with archive._snapshot_guard(data) as ready:
        if not ready:
            return
        with archive._lock(data, "judge-cache-writer"), index() as db:
            now = int(time.time())
            db.execute("DELETE FROM pins WHERE expires<=?", (now,))
            db.commit()
            for tier in (("hdd",) if preferred() == "hdd" else ("hdd", "ssd")):
                directory = root(tier)
                if directory is None or not directory.exists():
                    continue
                for row in candidates(db, tier, now, now - 30 * DAY):
                    if stopped():
                        return
                    remove(db, row)
                reserve(db, tier, 0, now)
                # Recover files left between publication and the index commit.
                known = {r[0] for r in db.execute("SELECT sha256 FROM bundles WHERE tier=?", (tier,))}
                for p in directory.iterdir():
                    if stopped():
                        return
                    if p.suffix == ".task":
                        try:
                            if p.stat().st_mtime < now - get_settings().job_timeout_seconds - 3600:
                                p.unlink(missing_ok=True)
                        except FileNotFoundError:
                            pass
                    elif p.suffix in (".building", ".moving") or (
                        p.suffix == ".zip" and HASH.fullmatch(p.stem) and p.stem not in known
                    ):
                        p.unlink(missing_ok=True)
            if preferred() == "ssd" and root("hdd"):
                for row in candidates(db, "ssd", now, now - DAY, limit=4):
                    if stopped():
                        return
                    move(db, row, "hdd", now)


def omit_ticket_logs(record):
    # Uvicorn includes query strings in access logs by default.
    args = record.args
    return not (isinstance(args, tuple) and len(args) >= 3
                and str(args[2]).startswith("/api/internal/judge-cache/"))


def _stream(source, member):
    with source:
        if member:
            with zipfile.ZipFile(source) as bundle, bundle.open("blobs/" + member) as entry:
                while block := entry.read(CHUNK):
                    yield block
        else:
            while block := source.read(CHUNK):
                yield block


@router.get("/api/internal/judge-cache/{checksum}/{member}", include_in_schema=False)
def download(checksum: str, member: str, job: str = "", until: int = 0, ticket: str = ""):
    # Rebuild the signed payload from fixed fields. Never resolve arbitrary paths.
    secret = get_settings().core_judge_token
    now = int(time.time())
    if not (secret and HASH.fullmatch(checksum) and HASH.fullmatch(member) and HASH.fullmatch(ticket)
            and len(job) == 32 and job.isascii() and job.isalnum() and now < until <= now + 3660):
        raise HTTPException(404)
    payload = f"editor-cache-v1\n{job}\n{checksum}\n{member}\n{until}".encode()
    expected = hmac.digest(secret.get_secret_value().encode(), payload, "sha256").hex()
    if not hmac.compare_digest(ticket, expected):
        raise HTTPException(404)
    if checksum == member:
        try:
            source = (root(preferred()) / (checksum + ".task")).open("rb")
        except FileNotFoundError:
            pass
        else:
            return StreamingResponse(_stream(source, None), media_type="application/octet-stream",
                                     headers={"Content-Length": str(os.fstat(source.fileno()).st_size)})
    for _ in range(2):
        with index() as db:
            row = db.execute("SELECT * FROM bundles WHERE sha256=?", (checksum,)).fetchone()
        if not row:
            raise HTTPException(404)
        size = row["size"] if member == checksum else json.loads(row["sizes"]).get(member)
        if size is None:
            raise HTTPException(404)
        try:
            source = path_for(row).open("rb")
        except FileNotFoundError:
            continue  # cold migration raced the lookup
        return StreamingResponse(_stream(source, None if member == checksum else member),
                                 media_type="application/octet-stream", headers={"Content-Length": str(size)})
    raise HTTPException(404)


def inventory(view, query, page):
    """Admin-only summary. Never expose origin, file paths, signed URLs or source."""
    size = 30
    tier = {"all": None, "ready": "ssd", "cold": "hdd"}[view]
    settings = get_settings()
    condition = "(instr(lower(title),lower(?)) OR instr(project,?) OR instr(sha256,?))"
    args = (query, query.lower(), query.lower())
    with index() as db:
        counts = dict(db.execute(f"SELECT tier,COUNT(*) FROM bundles WHERE {condition} GROUP BY tier", args))
        where = "AND tier=?" if tier else ""
        rows = db.execute(f"""SELECT sha256,project,title,tier,size,used,
            (SELECT count(*) FROM json_each(b.sizes)) members,
            (SELECT MAX(expires) FROM pins WHERE cache_key=b.cache_key AND expires>?) protected_until
            FROM bundles b WHERE {condition}
            {where} ORDER BY used DESC,cache_key LIMIT ? OFFSET ?""",
            (int(time.time()), *args, *((tier,) if tier else ()), size, (page - 1) * size))
        items = [{"service": "editor", "key": row["sha256"], "updated_at": row["used"],
                  "state": "ready" if row["tier"] == "ssd" else "evicted",
                  "size": row["size"] if row["tier"] == "ssd" else None,
                  "cold_size": row["size"] if row["tier"] == "hdd" else None,
                  "labels": [{"reference": row["project"], "title": row["title"] or "에디터 문제"}],
                  "members": row["members"], "protected_until": row["protected_until"]} for row in rows]
        totals = {"all": sum(counts.values()), "ready": counts.get("ssd", 0), "cold": counts.get("hdd", 0)}
        return {"enabled": settings.judge_cache_enabled, "ssd": capacity(db, "ssd"),
                "hdd": capacity(db, "hdd") if settings.judge_cache_hdd_bytes and root("hdd") else None,
                "items": items, "total": totals[view], "counts": totals, "page_size": size}
