"""Actual authoring-file boundaries use sparse input and bounded stream I/O."""
import hashlib
import tempfile

import pytest
from fastapi import HTTPException

from app.config import get_settings
from app.db import SessionLocal
from app.storage import blob_path, put_blob_file


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_real_authoring_file_cap_preserves_exact_bytes(owner, problem, tmp_path, monkeypatch, delta):
    monkeypatch.setattr(get_settings(), "data_dir", tmp_path / "owned-storage")
    size = 128 * 1024**2 + delta
    class BoundedReader:
        def __init__(self, stream):
            self.stream = stream
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def read(self, count=-1):
            assert 0 <= count <= 1024**2
            return self.stream.read(count)
        def readinto(self, target):
            assert len(target) <= 1024**2
            return self.stream.readinto(target)
    target = None
    try:
        with tempfile.TemporaryFile("w+b") as raw, SessionLocal() as db:
            raw.truncate(size)
            source = BoundedReader(raw)
            if delta > 0:
                monkeypatch.setattr(hashlib, "file_digest", lambda *_: pytest.fail("Oversized file was read"))
                with pytest.raises(HTTPException) as error:
                    put_blob_file(db, problem, source)
                assert error.value.status_code == 413
                return
            stored = put_blob_file(db, problem, source)
            db.commit()
            target = blob_path(stored["sha256"])
            assert stored["size"] == target.stat().st_size == size
            with target.open("rb") as stream:
                assert hashlib.file_digest(stream, "sha256").hexdigest() == stored["sha256"]
    finally:
        if target is not None:
            target.unlink(missing_ok=True)
