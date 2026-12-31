"""Live resource accounting for the isolated preparation controller.

The API can only read the status volume. It never sees the controller socket,
tool input, Docker metadata or any workspace paths.
"""
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import preparation_rpc, workspace_cleanup

LOG = logging.getLogger("preparation")
STATUS = Path("/run/zoj-preparation-status/status.json")
MAX_HISTORY = 24
INTERVAL = 3
STALE = 20
BUILDS = {"compile", "package-build"}


class Monitor:
    def __init__(self, settings, slots, path=STATUS):
        self.root = Path(settings.work_dir)
        self.path = path
        self.capacity = settings.preparation_slots
        self.builds = settings.preparation_build_slots
        self.slots = slots
        self.lock = threading.Lock()
        self.tasks = {}
        self.free = set(range(1, self.capacity + 1))
        self.stop = threading.Event()
        self.events = []
        self.idle_since = None
        self.next_attempt = 0
        self.failures = 0
        if path.is_file():
            try:
                previous = json.loads(path.read_bytes())
                self.events = previous["events"][:MAX_HISTORY]
                if previous["at"] < time.time() - STALE and not self.incident:
                    self.open("heartbeat", previous["at"] + STALE)
            except (ValueError, TypeError, KeyError, OSError):
                LOG.exception("Cannot read prior preparation health")

    @property
    def incident(self):
        return self.events[0] if self.events and self.events[0]["end"] is None else None

    def open(self, cause, at):
        if not self.incident:
            self.events.insert(0, {"start": at, "end": None, "cause": cause, "attempts": 0})
            del self.events[MAX_HISTORY:]
            LOG.warning("Preparation unavailable: %s", cause)
        elif cause == "cleanup":
            self.incident["cause"] = cause

    @contextmanager
    def track(self, role):
        key = object()
        with self.lock:
            workspace_cleanup.require_ready(self.root)
            task = {"role": role, "queued": int(time.time()), "started": None,
                    "slot": None, "build": False, "stage": "waiting"}
            self.tasks[key] = task
        try:
            yield task
        finally:
            with self.lock:
                del self.tasks[key]

    @contextmanager
    def held(self, task, build=False):
        with self.lock:
            if build:
                task["build"] = True
            else:
                task.update(slot=min(self.free), started=int(time.time()), stage="memory")
                self.free.remove(task["slot"])
        try:
            yield
        finally:
            with self.lock:
                if build:
                    task["build"] = False
                else:
                    self.free.add(task["slot"])
                    task["slot"] = None

    def stage(self, task, name):
        with self.lock:
            task["stage"] = name

    def recover_idle(self, at):
        # All tool requests enter track() before waiting for any resource.
        # Require an uninterrupted quiet period and an empty registry. Never
        # delete or kill a workload, clear a marker by hand, or ignore a lease.
        with self.lock:
            if self.tasks:
                self.idle_since = None
                return "draining"
            if self.idle_since is None:
                self.idle_since = at
            if at - self.idle_since < 6:
                return "draining"
            registry = self.root / ".workspace-registry"
            if (any(p != registry for p in self.root.iterdir())
                    or any(p.name not in {"registry.lock", workspace_cleanup.BLOCKED}
                           for p in registry.iterdir())):
                return "blocked"
            if at < self.next_attempt or self.incident["attempts"] >= 3:
                return "blocked"
            self.incident["attempts"] += 1
            self.next_attempt = at + 30
            status = workspace_cleanup.recover(self.root)
            if any(status.values()):
                return "blocked"
            workspace_cleanup.require_ready(self.root)
        return None

    def check(self, at):
        try:
            workspace_cleanup.require_ready(self.root)
        except workspace_cleanup.RecoveryBlocked:
            self.open("cleanup", at)
            try:
                state = self.recover_idle(at)
                if state:
                    return state
            except Exception:
                LOG.exception("Preparation recovery failed")
                return "blocked"
        self.idle_since = None
        try:
            # A fresh RPC must work before reporting a recovery.
            preparation_rpc.request(lambda: None)
        except Exception:
            self.failures += 1
            if self.failures >= 2 or self.incident:
                self.open("rpc", at)
                return "unreachable"
            return "checking"
        self.failures = 0
        if self.incident:
            self.incident["end"] = at
            self.next_attempt = 0
            LOG.info("Preparation RPC recovered")
        return "healthy"

    def publish(self):
        state = self.check(int(time.time()))
        with self.lock:
            tasks = [dict(t) for t in self.tasks.values()]
        capacity = self.slots.available() if hasattr(self.slots, "available") else self.capacity
        report = dict(at=int(time.time()), state=state, slots=self.capacity,
                      limit=capacity, builds=self.builds, events=self.events,
                      waiting=sum(t["slot"] is None for t in tasks),
                      building=sum(t["build"] for t in tasks),
                      active=[t for t in tasks if t["slot"] is not None])
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(report, separators=(",", ":")))
        temp.chmod(0o644)
        os.replace(temp, self.path)

    def watch(self):
        while not self.stop.wait(INTERVAL):
            try:
                self.publish()
            except Exception:
                # A broken status volume must not kill the dispatcher.
                LOG.exception("Cannot update preparation status")

    def start(self):
        threading.Thread(target=self.watch, name="preparation-health", daemon=True).start()
