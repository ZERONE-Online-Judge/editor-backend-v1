"""Resource checks shared by the scheduler and the import service."""
from contextlib import contextmanager
from pathlib import Path
import shutil
import threading
import time

GIB = 1024**3
# Leave space for logs, the DB, and recovery even while the queue is full.
DISK_FLOOR = 12 * GIB
RAM_FLOOR = 8 * GIB


def memory_available():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("MemAvailable unavailable")


def saturated(resource, threshold):
    path = Path("/proc/pressure") / resource
    if not path.is_file():
        return False
    fields = path.read_text().splitlines()[0].split()
    return float(dict(entry.split("=") for entry in fields[1:])["avg10"]) >= threshold


def can_start(settings, running):
    """Pause claims under sustained pressure. Existing leases keep running."""
    if settings.env != "production":
        return True
    if shutil.disk_usage(settings.data_dir).free < DISK_FLOOR or memory_available() < RAM_FLOOR:
        return False
    return not running or not (saturated("cpu", 75) or saturated("io", 40))


class ImportBudget:
    """Reserve the ZIP and expanded project before fetching a private source."""
    def __init__(self):
        self.condition = threading.Condition()
        self.reserved = 0

    @contextmanager
    def reserve(self, settings, timeout=30):
        from .domain import fail
        charge = settings.max_archive_bytes + settings.max_project_bytes
        deadline = time.monotonic() + timeout
        with self.condition:
            while settings.env == "production" and (
                shutil.disk_usage(settings.data_dir).free < DISK_FLOOR + self.reserved + charge
                or memory_available() < RAM_FLOOR
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    fail("import_busy", "문제 자료를 가져올 저장 공간이나 메모리가 부족합니다. 잠시 후 다시 시도하세요.", 503)
                self.condition.wait(min(1, remaining))
            self.reserved += charge
        try:
            yield
        finally:
            with self.condition:
                self.reserved -= charge
                self.condition.notify_all()


import_budget = ImportBudget()


class WorkspaceSlots:
    """Charge full TaskFS geometry before starting a helper on the shared SSD."""

    def __init__(self, root, slots):
        from .taskfs_docker import DISK_BYTES, OPAQUE_EXTRA_BYTES
        self.root = root
        self.slots = slots
        self.image = DISK_BYTES
        self.charge = DISK_BYTES + OPAQUE_EXTRA_BYTES
        self.condition = threading.Condition()
        self.active = 0

    def available(self):
        # Already allocated images are included in df's used bytes. Count back
        # only their actual blocks, never a sparse size or a future allocation.
        from stat import S_ISREG
        allocated = 0
        if self.active:
            for image in (self.root / ".taskfs").glob("task-*/backing.ext4"):
                try:
                    info = image.lstat()
                except FileNotFoundError:
                    continue
                if S_ISREG(info.st_mode) and info.st_nlink == 1:
                    allocated += min(self.image, info.st_blocks * 512)
        usable = shutil.disk_usage(self.root).free + min(allocated, self.active * self.image)
        return min(self.slots, max(0, (usable - DISK_FLOOR) // self.charge))

    def acquire(self, *, timeout):
        with self.condition:
            if self.active >= self.available():
                self.condition.wait(timeout)
                return False
            self.active += 1
            return True

    def release(self):
        with self.condition:
            if self.active <= 0:
                raise ValueError("No preparation slot held")
            self.active -= 1
            self.condition.notify()
