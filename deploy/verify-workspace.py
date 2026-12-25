"""Verify a pre-copied SSD tree at handoff, with both mounts read-only."""
import os
from pathlib import Path
import stat
import sys


def tree(root, *, replica=False):
    ignore = {"imports", "archive", "work", ".archive-locks"}
    if replica:
        ignore.add(".workspace-uuid")
    for directory, children, names in os.walk(root, onerror=fail):
        if directory == str(root):
            children[:] = [name for name in children if name not in ignore]
            names = [name for name in names if name not in ignore]
        for name in children:
            if os.path.islink(os.path.join(directory, name)):
                raise ValueError("Unexpected symlink in Editor storage")
        for name in names:
            path = os.path.join(directory, name)
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Unexpected file in Editor storage")
            yield path[len(str(root)) + 1:], info.st_size, info.st_mtime_ns


def fail(error):
    raise error


def verify(source, copy):
    # Contents were hashed during the live pre-copy. Compare immutable file
    # identities again while API and worker are both stopped.
    for original, replica, is_copy in [(source, copy, False), (copy, source, True)]:
        count = 0
        for path, size, modified in tree(original, replica=is_copy):
            other = os.lstat(os.path.join(replica, path))
            if not stat.S_ISREG(other.st_mode) or (other.st_size, other.st_mtime_ns) != (size, modified):
                raise ValueError("Editor data changed. Refresh and verify the copy before switching.")
            count += 1
        if not count:
            raise ValueError("Empty Editor workspace")
    print(f"Workspace comparison passed for {count} files")


if __name__ == "__main__":
    source, copy = Path("/original"), Path("/copy")
    if (not source.is_mount() or not copy.is_mount() or source.stat().st_dev == copy.stat().st_dev
            or (copy / ".workspace-uuid").read_text().strip() != sys.argv[1]):
        raise ValueError("Invalid Editor workspace mounts")
    verify(source, copy)
