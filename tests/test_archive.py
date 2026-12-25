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
from app.storage import blob_path, put_blob, read_blob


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
                  result={"package": {"sha256": hashlib.sha256(package).hexdigest(), "size": len(package)}})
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
