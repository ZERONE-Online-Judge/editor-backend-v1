"""The SSD carries the mount identity and scratch only after host cutover."""
from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import io
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import zipfile

from .admission import GIB

MAX_STORED = 850 * GIB
HEADROOM = 50 * GIB
# Even while replacing a file retain space for the journal, index and directories.
MIN_TEMP_FREE = GIB
METADATA = 16 * 1024**2


class CapacityError(OSError):
    def __init__(self, required):
        self.required = required
        super().__init__("에디터 저장 공간이 부족합니다. 잠시 후 다시 시도해 주세요.")


def enabled(data):
    return (data / ".hdd-store").is_file()


def active(data):
    marker = data / ".hdd-store"
    if not enabled(data):
        if marker.is_symlink() or (data / "archive" / "active").exists():
            raise RuntimeError("Editor HDD marker missing")
        return data
    from .archive import ArchiveError, archive_root
    root = archive_root(data)
    if (root is None or marker.is_symlink() or marker.read_bytes() != (root / ".editor-volume").read_bytes()
            or (root / "active").is_symlink() or not (root / "active").is_dir()):
        raise ArchiveError("Invalid Editor HDD storage")
    return root / "active"


# A response may still be streaming after the endpoint returns. Keep shared
# leases until ASGI finishes sending it, or the worker completes its job.
_readers = ContextVar("editor_readers", default=None)
# Some Python builds omit the Linux OFD constants even on supported hosts.
_SETLK = getattr(fcntl, "F_OFD_SETLK", 37)
_SETLKW = getattr(fcntl, "F_OFD_SETLKW", 38)


@contextmanager
def reading():
    files = {}
    token = _readers.set(files)
    try:
        yield
    finally:
        _readers.reset(token)
        for handle in files.values():
            handle.close()


class ReadLifetime:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        with reading():
            await self.app(scope, receive, send)


def _lease(data):
    directory = data / ".archive-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / "readers"


def _region(key, mode):
    # Linux 64-bit struct flock. OFD locks are owned by the open description,
    # so closing one request never releases another thread's locks. Each key
    # occupies a byte range beyond EOF without allocating file data.
    if sys.platform != "linux" or struct.calcsize("@hhqqi0q") != 32:
        raise RuntimeError("HDD leases require a 64-bit Linux host")
    kind = "file:" if isinstance(key, Path) else "project:"
    offset = int.from_bytes(hashlib.sha256((kind + str(key)).encode()).digest()[:7], "big")
    return struct.pack("@hhqqi0q", mode, os.SEEK_SET, offset, 1, 0)


def pin(data, key):
    readers = _readers.get()
    if readers is None or not enabled(data):
        return
    # One descriptor per request/job even for projects with thousands of blobs.
    if data not in readers:
        handle = _lease(data).open("a+b")
        if readers.setdefault(data, handle) is not handle:
            handle.close()
    fcntl.fcntl(readers[data], _SETLKW, _region(key, fcntl.F_RDLCK))


@contextmanager
def unused(data, key):
    if not enabled(data):
        yield True
        return
    with _lease(data).open("a+b") as handle:
        try:
            fcntl.fcntl(handle, _SETLK, _region(key, fcntl.F_WRLCK))
        except BlockingIOError:
            yield False
        else:
            yield True


def remaining(usage):
    return min(MAX_STORED - usage.used, usage.free - HEADROOM) - METADATA


@contextmanager
def writer(data):
    """Serialize check + allocation across both API slots and the worker."""
    if not enabled(data):
        yield None
        return
    root = active(data).parent
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield root
    finally:
        os.close(fd)


def check(root, size, *, replacing=0, temporary=False):
    if root is None:
        return
    usage = shutil.disk_usage(root)
    required = (size + 4095) // 4096 * 4096
    if required > usage.free - MIN_TEMP_FREE:
        raise CapacityError(required)
    if not temporary and required - replacing > remaining(usage):
        raise CapacityError(max(0, required - replacing))


def publish(data, path, source, size, digest=None):
    from .archive import _install, make_room
    if enabled(data):
        make_room(data, (size + 4095) // 4096 * 4096, path.relative_to(active(data)))
    with writer(data) as root:
        check(root, size)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".write-", delete=False) as out:
            tmp = Path(out.name)
            try:
                source.seek(0)
                shutil.copyfileobj(source, out, 1024**2)
                out.flush()
                if out.tell() != size:
                    raise OSError("Editor file size changed during publication")
                if digest:
                    out.seek(0)
                    if hashlib.file_digest(out, "sha256").hexdigest() != digest:
                        raise OSError("Editor file checksum changed during publication")
                os.fsync(out.fileno())
                _install(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)


def render(data, path, payload):
    publish(data, path, io.BytesIO(payload), len(payload))


@contextmanager
def package(data, path):
    # Source reads can themselves trigger restores. Build on scratch before
    # acquiring the HDD writer lock, then charge the exact ZIP length.
    scratch = data / "imports"
    scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=scratch) as temp:
        with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as output:
            yield output
        publish(data, path, temp, temp.tell())
