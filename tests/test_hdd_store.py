from concurrent.futures import ThreadPoolExecutor
import fcntl
import gzip
import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from app import archive, hdd_store as store, judge_cache as cache
from app.config import get_settings
from app.db import SessionLocal
from app.storage import blob_path, put_blob, read_blob, read_blob_prefix
from app.trash_files import remove


@pytest.fixture
def disk(tmp_path, monkeypatch):
    data = tmp_path / "ssd"
    data.mkdir()
    hdd = tmp_path / "hdd"
    hdd.mkdir()
    (hdd / "active").mkdir()
    for marker in (data / ".hdd-store", data / ".archive-uuid", hdd / ".editor-volume"):
        marker.write_bytes(b"expected")
    monkeypatch.setattr(get_settings(), "data_dir", data)
    monkeypatch.setattr(archive, "archive_root", lambda _: hdd)
    monkeypatch.setattr(store, "HEADROOM", 0)
    monkeypatch.setattr(store, "MAX_STORED", 2**63)
    return data, hdd


def store_blob(data, problem):
    with SessionLocal() as db:
        sha = put_blob(db, problem, data)["sha256"]
        db.commit()
    target = blob_path(sha)
    os.utime(target, (1, 1))
    return target


def test_one_representation_and_backup_guard(disk, problem):
    data, hdd = disk
    original = b"hello world" * 20000
    hot = store_blob(original, problem)
    rel = hot.relative_to(hdd / "active")
    cold = hdd / rel.with_suffix(".gz")
    assert not (data / rel).exists()
    for snapshot in (False, True):
        os.utime(hot, (1, 1))
        assert archive.evict(data, rel, 10, hot.name, len(original)) == len(original)
        assert not hot.exists() and gzip.decompress(cold.read_bytes()) == original
        assert read_blob_prefix(hot.name, 5) == b"hello" and not hot.exists()
        fd = os.open(data, os.O_DIRECTORY)
        try:
            if snapshot:
                fcntl.flock(fd, fcntl.LOCK_EX)
            with ThreadPoolExecutor(6) as pool:
                assert list(pool.map(read_blob, [hot.name]*12)) == [original]*12
            assert cold.exists() == snapshot
        finally:
            os.close(fd)
        archive.finish_restores(data, lambda: False)
        assert hot.exists() and not cold.exists()
    remove(data, hdd, rel)
    assert not hot.exists()


def test_low_space_never_loses_last_good_copy(disk, monkeypatch, problem):
    data, hdd = disk
    hot = store_blob(b"abc" * 50000, problem)
    rel = hot.relative_to(hdd / "active")
    cold = hdd / rel.with_suffix(".gz")
    assert archive.evict(data, rel, 10, hot.name, hot.stat().st_size)
    monkeypatch.setattr(store, "HEADROOM", 50 * store.GIB)
    monkeypatch.setattr(store.shutil, "disk_usage", lambda root: SimpleNamespace(
        free=store.HEADROOM + store.METADATA, used=123))
    with pytest.raises(store.CapacityError):
        read_blob(hot.name)
    assert cold.is_file() and not hot.exists()
    assert not list(hot.parent.glob(".restore-*"))
    monkeypatch.setattr(store, "HEADROOM", 0)
    monkeypatch.setattr(store, "MAX_STORED", 123)
    with pytest.raises(store.CapacityError):
        store.publish(data, hot, io.BytesIO(b"bad"), 3)
    assert not hot.exists()


def test_disk_mismatch_fails_closed(disk):
    data, hdd = disk
    (hdd / ".editor-volume").write_text("other")
    with pytest.raises(archive.ArchiveError):
        blob_path("a"*64)
    assert not (data / "blobs").exists()


def test_packages_and_bundles_live_only_on_hdd(disk, monkeypatch):
    data, hdd = disk
    monkeypatch.setattr(get_settings(), "judge_cache_enabled", True)
    path = store.active(data) / "packages" / "test.zip"
    with store.package(data, path) as output:
        output.writestr("file", b"123")
    with zipfile.ZipFile(path) as z:
        assert z.read("file") == b"123"
    assert not (data / "packages").exists()
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = {"testcases": [{"input_sha": sha, "answer_sha": sha}], "resources": [],
                "project_id": "0"*32, "operation_id": "a"*32}
    first = cache.prepare(manifest, {sha: path})
    assert first == cache.prepare(manifest, {sha: path})
    assert cache.inventory("all", "", 1)["counts"] == {"all": 1, "ready": 0, "cold": 1}
    cache.publish_task(path, sha)
    cache.maintain(lambda: False)
    assert (hdd / "judge-cache" / (sha+".task")).is_file()
    cache.release_task(sha)
    assert not (data / "judge-cache").exists()


def test_concurrent_reservations_serialize(disk, monkeypatch):
    data, hdd = disk
    monkeypatch.setattr(store, "HEADROOM", 50 * store.GIB)
    def usage(root):
        used = sum(p.stat().st_size for p in (hdd / "active").iterdir() if p.name.isdecimal())
        return SimpleNamespace(free=store.HEADROOM+store.METADATA+4096-used, used=used)
    monkeypatch.setattr(store.shutil, "disk_usage", usage)
    def publish(name):
        try:
            store.publish(data, store.active(data) / str(name), io.BytesIO(b"x"*4096), 4096)
            return True
        except store.CapacityError:
            return False
    with ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(publish, range(8))) == 1


def fill_disk(monkeypatch, hdd):
    # Use real allocation deltas without filling the test host.
    def blocks():
        return sum(p.stat().st_blocks * 512 for p in hdd.rglob("*") if p.is_file())
    baseline = blocks()
    def usage(root):
        delta = blocks() - baseline
        return SimpleNamespace(used=850*store.GIB+delta, free=50*store.GIB-delta)
    monkeypatch.setattr(store, "MAX_STORED", 850*store.GIB)
    monkeypatch.setattr(store, "HEADROOM", 50*store.GIB)
    monkeypatch.setattr(store, "METADATA", 4096)
    monkeypatch.setattr(store.shutil, "disk_usage", usage)
    return usage


@pytest.mark.parametrize("protected", ["reader", "project", "queued", "running", "recent"])
def test_full_disk_only_compresses_idle_files(disk, monkeypatch, problem, protected):
    from app.db import Job, Problem
    data, hdd = disk
    with SessionLocal() as db:
        owner = db.get(Problem, problem).owner_id
        busy = Problem(owner_id=owner, slug="busy", document={}, updated_at=1)
        idle = Problem(owner_id=owner, slug="idle", document={}, updated_at=2)
        db.add_all([busy, idle])
        db.flush()
        busy_id, idle_id = busy.id, idle.id
        if protected in {"queued", "running"}:
            db.add(Job(kind="verify", problem_id=busy_id, user_id=owner, document={}, workspace_version=0,
                       revision=0, document_hash="b"*64, status=protected, created_at=1))
        db.commit()
    target = store_blob(b"r"*64000, problem)
    rel = target.relative_to(hdd / "active")
    assert archive.evict(data, rel, 10, target.name, target.stat().st_size)
    busy = store_blob(b"b"*120000, busy_id)
    idle = store_blob(b"i"*120000, idle_id)
    usage = fill_disk(monkeypatch, hdd)
    with store.reading():
        if protected == "reader":
            assert read_blob(busy.name) == b"b"*120000
            os.utime(busy, (1, 1))  # A long download outlives the grace period.
        elif protected == "project":
            archive.record_access(busy_id)
            os.utime(data / ".project-use" / busy_id, (1, 1))
        elif protected == "recent":
            busy.touch()
        assert read_blob(target.name) == b"r"*64000
    assert busy.is_file() and not idle.exists()
    assert usage(hdd).free >= 50 * store.GIB
    assert (hdd / idle.relative_to(hdd / "active").with_suffix(".gz")).exists()
    assert not (hdd / rel.with_suffix(".gz")).exists()


def test_full_disk_never_overcounts_incompressible_files(disk, monkeypatch, problem):
    from app.db import Problem
    data, hdd = disk
    with SessionLocal() as db:
        db.get(Problem, problem).updated_at = 1
        db.commit()
    requested = store_blob(b"r"*64000, problem)
    rel = requested.relative_to(hdd / "active")
    assert archive.evict(data, rel, 10, requested.name, requested.stat().st_size)
    other = store_blob(os.urandom(256000), problem)
    fill_disk(monkeypatch, hdd)
    with pytest.raises(store.CapacityError):
        read_blob(requested.name)
    assert other.is_file() and not requested.exists()
    assert (hdd / rel.with_suffix(".gz")).exists()
    assert not list(hdd.rglob(".write-*"))


def test_hdd_backup_manifest(disk):
    from deploy.backup.editor_backup import validate_blobs
    data, hdd = disk
    source = b"input" * 20000
    sha = hashlib.sha256(source).hexdigest()
    rel = Path("blobs", sha[:2], sha)
    manifest = {"blobs": [{"sha256": sha, "size": len(source)}]}
    path = store.active(data) / rel
    store.publish(data, path, io.BytesIO(source), len(source), sha)
    assert validate_blobs(data, manifest, hashes=True, archive=hdd) == 1
    os.utime(path, (1, 1))
    assert archive.evict(data, rel, 10, sha, len(source))
    assert validate_blobs(data, manifest, hashes=True, archive=hdd) == 1


def test_large_project_pins_share_one_descriptor_per_reader(disk):
    data, _ = disk
    with store.reading():
        for n in range(5000):
            store.pin(data, Path("blobs", str(n)))
        assert len(store._readers.get()) == 1
        with store.reading():
            store.pin(data, Path("blobs/4999"))
        for n in (0, 2500, 4999):
            with store.unused(data, Path("blobs", str(n))) as free:
                assert not free
        with store.unused(data, Path("blobs/5000")) as free:
            assert free
    with store.unused(data, Path("blobs/4999")) as free:
        assert free
