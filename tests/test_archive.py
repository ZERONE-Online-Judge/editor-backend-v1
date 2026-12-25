from concurrent.futures import ThreadPoolExecutor
import fcntl
import gzip
import hashlib
import os
from pathlib import Path
import time

import pytest

from app import archive
from app.config import get_settings
from app.db import Blob, Job, Problem, SessionLocal
from app.package_reuse import package_path
from app.storage import blob_path, put_blob, read_blob, read_blob_prefix


@pytest.fixture
def data(tmp_path, monkeypatch):
    data = tmp_path / "hot"
    data.mkdir()
    monkeypatch.setattr(get_settings(), "data_dir", data)
    return data


@pytest.fixture
def tier(data, tmp_path, monkeypatch):
    cold = tmp_path / "cold"
    cold.mkdir()
    (data / ".archive-uuid").touch()
    monkeypatch.setattr(archive, "archive_root", lambda _: cold)
    monkeypatch.setattr(archive, "DISK_FLOOR", 0)
    monkeypatch.setattr(archive.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 500*archive.GIB}))
    return data, cold


def age(path):
    os.utime(path, (1, 1))


def test_review_reads_only_prefixes_without_restoring(tier, problem, monkeypatch):
    from app.review_report import build
    from app.schema import empty_document

    data, cold = tier
    doc = empty_document("Bounds")
    source = b'int main(){registerValidation(argc,argv);int n=inf.readInt(1,100,"N");}'
    payload = b"50\n" + b"7 " * 2_000_000
    with SessionLocal() as db:
        validator = put_blob(db, problem, source)
        sha = put_blob(db, problem, payload)["sha256"]
        db.commit()
    doc["validator"] = "validator.cpp"
    doc["files"]["validator.cpp"] = dict(validator, name="validator.cpp", language="cpp17", kind="source")
    doc["testsets"]["tests"]["tests"]["1"] = dict(index=1, input_sha=sha, command="")
    paths = [blob_path(key) for key in (validator["sha256"], sha)]
    for path in paths:
        age(path)
    expected = build(doc)
    assert any(item["code"] == "NO_MAXIMUM_INPUT" for item in expected["items"])
    for path in paths:
        assert archive.evict(data, path.relative_to(data), 10, path.name, path.stat().st_size)
    packed = cold / "blobs" / sha[:2] / (sha + ".gz")
    reads = []
    read1 = gzip.GzipFile.read1

    def trace(stream, size):
        chunk = read1(stream, min(71, size))
        if Path(stream.name) == packed:
            reads.append(chunk)
        return chunk

    with monkeypatch.context() as patch:
        patch.setattr(gzip.GzipFile, "read1", trace)
        patch.setattr(archive, "materialize", lambda *_: pytest.fail("review attempted a restore"))
        report = build(doc)
    assert report["items"] == expected["items"]
    assert report["constraint_comparison"] == expected["constraint_comparison"]
    assert b"".join(reads) == payload[:256]
    assert not any(path.exists() for path in paths)
    assert read_blob(sha) == payload
    assert paths[1].is_file() and not paths[0].exists() and packed.is_file()


def test_review_rejects_bad_samples_without_restoring(tier):
    data, cold = tier
    sha = hashlib.sha256(b"50\n").hexdigest()
    path = data / "blobs" / sha[:2] / sha
    packed = cold / "blobs" / sha[:2] / (sha + ".gz")
    packed.parent.mkdir(parents=True)
    for invalid in (b"invalid", gzip.compress(b"50\n")[:-3], gzip.compress(b"51\n")):
        packed.write_bytes(invalid)
        with pytest.raises(OSError):
            read_blob_prefix(sha, 256)
    with pytest.raises(ValueError):
        read_blob_prefix(sha, -1)
    assert not path.exists()


def test_no_disk_never_reclaims_files(data):
    value = b"local"
    digest = hashlib.sha256(value).hexdigest()
    path = blob_path(digest)
    path.parent.mkdir(parents=True)
    path.write_bytes(value)
    age(path)
    args = (data, path.relative_to(data), 10, digest, len(value))
    assert not archive.evict(*args)
    (data / ".archive-uuid").write_text("00000000-0000-0000-0000-000000000001")
    (data / "archive").mkdir()
    with pytest.raises(archive.ArchiveError):
        archive.evict(*args)
    assert path.read_bytes() == value


def test_sweep_and_parallel_reuse(tier, problem):
    data, cold = tier
    original = b"contest\n" * 20000
    package = b"zip bytes"
    with SessionLocal() as db:
        sha = put_blob(db, problem, original)["sha256"]
        doc = db.get(Problem, problem)
        doc.updated_at = 1
        job = Job(kind="package", problem_id=problem, user_id=doc.owner_id, document={},
                  workspace_version=0, revision=0, document_hash="b"*64, status="completed", created_at=1, finished_at=2,
                  result={"output": "raw\x00bytes", "package": {"sha256": hashlib.sha256(package).hexdigest(), "size": len(package)}})
        db.add(job)
        db.commit()
    hot = blob_path(sha)
    zip_path = package_path(job)
    zip_path.parent.mkdir()
    zip_path.write_bytes(package)
    age(hot)
    age(zip_path)
    assert archive.sweep(lambda: False, dry_run=True)["files"] == 2
    assert hot.exists()
    assert archive.sweep(lambda: False)["files"] == 2
    assert not hot.exists() and not zip_path.exists()
    packed = cold / "blobs" / sha[:2] / (sha + ".gz")
    assert packed.stat().st_size < len(original)
    assert gzip.decompress(packed.read_bytes()) == original
    with ThreadPoolExecutor(16) as executor:
        assert list(executor.map(read_blob, [sha] * 40)) == [original] * 40
    assert hot.exists() and packed.exists()
    assert package_path(job).read_bytes() == package
    assert archive.sweep(lambda: False)["files"] == 0
    age(hot)
    assert archive.sweep(lambda: False)["files"] == 1
    packed.write_bytes(gzip.compress(b"x" * len(original)))
    with pytest.raises(archive.ArchiveError, match="SHA-256"):
        read_blob(sha)
    assert not hot.exists() and not list(hot.parent.glob(".restore-*"))


def test_recent_shared_project_pins_old_file(tier, problem):
    data, _ = tier
    with SessionLocal() as db:
        first = db.get(Problem, problem)
        sha = put_blob(db, problem, b"shared")["sha256"]
        first.updated_at = 1
        recent = Problem(owner_id=first.owner_id, slug="recent", document={})
        db.add(recent)
        db.flush()
        db.add(Blob(problem_id=recent.id, sha256=sha, size=6))
        db.commit()
    path = blob_path(sha)
    age(path)
    assert archive.sweep(lambda: False)["files"] == 0
    assert path.read_bytes() == b"shared"


def test_snapshot_and_bad_checksum_preserve_hot_copy(tier):
    data, cold = tier
    sha = hashlib.sha256(b"valid").hexdigest()
    path = blob_path(sha)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"valid")
    age(path)
    fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert archive.evict(data, path.relative_to(data), time.time(), sha, 5) == 0
    finally:
        os.close(fd)
    path.write_bytes(b"wrong")
    age(path)
    with pytest.raises(archive.ArchiveError):
        archive.evict(data, path.relative_to(data), time.time(), sha, 5)
    assert path.exists() and not list(cold.rglob("*.gz"))


def test_pressure_evicts_one_whole_lru_problem_and_preserves_shared_files(tier, problem, owner, monkeypatch):
    data, cold = tier
    settings = get_settings()
    assert settings.active_file_limit_bytes == 200 * 1024**3
    now = int(time.time())
    with SessionLocal() as db:
        opened = db.get(Problem, problem)
        opened.updated_at = now - 8 * archive.DAY
        lru = Problem(owner_id=opened.owner_id, slug="oldest", document={}, updated_at=now - 6 * archive.DAY)
        other = Problem(owner_id=opened.owner_id, slug="newer", document={}, updated_at=now - 2 * archive.DAY)
        db.add_all([lru, other])
        db.flush()
        payloads = [b"open", b"first", b"second", b"new", b"shared"]
        keys = [put_blob(db, project.id, contents)["sha256"] for project, contents in
                zip([opened, lru, lru, other, lru], payloads)]
        put_blob(db, other.id, payloads[-1])
        db.commit()
    paths = [blob_path(key) for key in keys]
    for path in paths:
        age(path)
    # Opening an existing problem must refresh recency without editing its statement.
    assert owner.get(f"/api/problems/{problem}").status_code == 200
    assert (data / ".project-use" / problem).is_file()
    with SessionLocal() as db:
        assert db.get(Problem, problem).updated_at == now - 8 * archive.DAY
    for name in ("work", "imports", "archive", "maintenance"):
        (data / name).mkdir(exist_ok=True)
        (data / name / "large").write_bytes(b"x" * 50000)
    physical = sum(path.stat().st_blocks * 512 for path in paths)
    assert archive.active_bytes(data, lambda: False) == physical
    monkeypatch.setattr(settings, "active_file_limit_bytes", physical)
    assert archive.sweep(lambda: False, idle=False)["files"] == 0
    monkeypatch.setattr(settings, "active_file_limit_bytes", physical - 1)
    assert archive.sweep(lambda: False, dry_run=True)["files"] == 2
    assert all(path.exists() for path in paths)
    result = archive.sweep(lambda: False, idle=False)
    assert (result["files"], result["excess_bytes"], result["remaining_excess_bytes"]) == (2, 1, 0)
    assert [path.exists() for path in paths] == [True, False, False, True, True]
    assert len(list(cold.rglob("*.gz"))) == 2
    assert read_blob(keys[1]) == payloads[1]
    assert archive.sweep(lambda: False, idle=False)["files"] == 0


@pytest.mark.parametrize("state", ["queued", "running"])
def test_pressure_keeps_jobs_and_recent_restores(tier, problem, state, monkeypatch):
    data, _ = tier
    monkeypatch.setattr(get_settings(), "active_file_limit_bytes", 1)
    with SessionLocal() as db:
        doc = db.get(Problem, problem)
        doc.updated_at = 1
        key = put_blob(db, problem, b"protected")["sha256"]
        job = Job(kind="verify", problem_id=problem, user_id=doc.owner_id, document={},
                  workspace_version=0, revision=0, document_hash="b"*64, status=state, created_at=1)
        db.add(job)
        db.commit()
        path = blob_path(key)
        age(path)
        assert archive.sweep(lambda: False, idle=False)["remaining_excess_bytes"] > 0
        assert path.is_file()
        job.status = "completed"
        job.finished_at = 2
        db.commit()
    assert archive.sweep(lambda: False, idle=False)["files"] == 1
    assert read_blob(key) == b"protected"
    assert archive.sweep(lambda: False, idle=False)["files"] == 0
    assert path.exists()


def test_pressure_bypasses_inventory_when_entire_disk_is_below_limit(tier, monkeypatch):
    monkeypatch.setattr(archive.shutil, "disk_usage", lambda _: type("Usage", (), {"used": 42}))
    monkeypatch.setattr(archive, "active_bytes", lambda *args: pytest.fail("unnecessary walk"))
    assert archive.sweep(lambda: False, idle=False)["files"] == 0


def test_manual_project_archive_ignores_age_but_not_shared_or_busy_files(tier, problem):
    data, cold = tier
    with SessionLocal() as db:
        selected = db.get(Problem, problem)
        selected.updated_at = int(time.time()) - archive.DAY
        other = Problem(owner_id=selected.owner_id, slug="other", document={}, updated_at=1)
        db.add(other)
        db.flush()
        only = put_blob(db, problem, b"only")["sha256"]
        shared = put_blob(db, problem, b"shared")["sha256"]
        put_blob(db, other.id, b"shared")
        excluded = put_blob(db, other.id, b"other")["sha256"]
        db.commit()
    paths = [blob_path(key) for key in [only, shared, excluded]]
    for path in paths:
        age(path)
    assert archive.sweep(lambda: False, project_id=problem, dry_run=True)["files"] == 1
    assert archive.sweep(lambda: False, project_id=problem)["files"] == 1
    assert [path.exists() for path in paths] == [False, True, True]
    assert gzip.decompress(next(cold.rglob("*.gz")).read_bytes()) == b"only"
    assert read_blob(only) == b"only"
    assert archive.sweep(lambda: False, project_id=problem)["files"] == 0
