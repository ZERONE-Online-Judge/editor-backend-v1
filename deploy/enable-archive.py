#!/usr/bin/env python3
"""Opt in on a pre-mounted, empty data disk. Never creates a filesystem."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
from uuid import UUID

ROOT = Path("/srv/zoj-editor")
WORKSPACE = ROOT / "config/workspace.uuid"
DATA = (Path("/var/lib/docker/volumes/zoj-taskfs-pool-2bf54ee20e54af47bd7f7a47/_data/editor-data")
        if WORKSPACE.exists() else ROOT / "data")
COLD = Path("/var/lib/docker/volumes/zoj-editor-archive/_data")


def create_marker(path, uuid):
    with path.open("x") as stream:
        stream.write(uuid + "\n")
        stream.flush()
        os.fchmod(stream.fileno(), 0o644)
        os.fsync(stream.fileno())
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def enable(uuid):
    if os.geteuid() or os.uname().nodename != "zoj-editor":
        raise SystemExit("Run on the Editor host as root")
    with (ROOT / "config/deploy.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if WORKSPACE.exists() and (DATA / ".workspace-uuid").read_bytes() != WORKSPACE.read_bytes():
            raise SystemExit("Wrong workspace identity")
        if COLD.is_symlink() or not COLD.is_mount():
            raise SystemExit("Missing dedicated archive mount")
        record, = json.loads(subprocess.check_output([
            "findmnt", "--json", "--mountpoint", str(COLD), "--output", "TARGET,UUID,FSTYPE,OPTIONS"
        ]))["filesystems"]
        if (not uuid or record["uuid"] != uuid or record["fstype"] != "ext4"
                or not {"rw", "nodev", "nosuid", "noexec"} <= set(record["options"].split(","))
                or COLD.stat().st_dev in {DATA.stat().st_dev, Path("/srv/zoj-editor-backup").stat().st_dev}):
            raise SystemExit("Wrong filesystem or mount options")
        if (DATA / ".archive-uuid").exists() or any(path.name not in {"lost+found", ".editor-volume"} for path in COLD.iterdir()):
            raise SystemExit("Archive already configured or disk not empty")
        os.chown(COLD, 0, 1000)
        os.chmod(COLD, 0o770)
        identity = COLD / ".editor-volume"
        if not identity.exists():
            create_marker(identity, uuid)
        if identity.is_symlink() or identity.read_text().strip() != uuid:
            raise SystemExit("Archive identity mismatch")
        create_marker(DATA / ".archive-uuid", uuid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("uuid", type=UUID)
    enable(str(parser.parse_args().uuid))
