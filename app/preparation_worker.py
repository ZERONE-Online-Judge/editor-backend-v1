"""Isolated tool dispatcher. No access to the Editor data store, API or network."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import select
import signal
import socket
import socketserver
import stat
import subprocess
import threading
import time

from .config import MAX_PREPARATION_SLOTS, get_settings
from .execution_protocol import MAX_WIRE_BYTES, TOOL_KINDS, validate_payload, validate_result
from .judge_catalog import CATALOG_DIGEST
from .parallel import memory_budget, MEMORY_BUDGET_BYTES
from .preparation_monitor import BUILDS, Monitor
from .preparation_rpc import SOCKET, receive, send, reservation
from .sandbox import Sandbox
from .workspace_cleanup import recover, require_ready

LOG = logging.getLogger("preparation")
MIB = 1024**2


# Docker snapshots available /dev entries when each trusted TaskFS helper
# starts. On a freshly booted host the kernel may expose just eight loops.
# Materialize free devices before admitting work, without attaching a file
# or modifying any existing association. Only the pinned bootstrap gets
# loop-control, never the caller or the compiler/runtime containers.
_LOOP_SETUP = """
import errno, fcntl, os, sys
remaining = int(sys.argv[1])
if not 1 <= remaining <= MAX_LOOPS:
    raise ValueError("invalid loop count")
with open('/dev/loop-control', 'rb+', buffering=0) as ctl:
    for index in range(128):
        try:
            fcntl.ioctl(ctl, 0x4C80, index)  # LOOP_CTL_ADD
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise
        path = '/sys/block/loop' + str(index)
        if os.path.isdir(path) and not os.path.exists(path + '/loop/backing_file'):
            remaining -= 1
            if remaining == 0:
                break
if remaining:
    raise RuntimeError("insufficient free loop devices")
""".replace("MAX_LOOPS", str(MAX_PREPARATION_SLOTS + 2))


def prepare_loop_devices(helper, slots):
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", helper)
            or type(slots) is not int or not 1 <= slots <= MAX_PREPARATION_SLOTS):
        raise ValueError("invalid preparation bootstrap")
    subprocess.run(["docker", "run", "--rm", "--network=none", "--read-only",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--device=/dev/loop-control:rw", "--memory=64m", "--pids-limit=8",
                    "--entrypoint=python", helper, "-IBS", "-c", _LOOP_SETUP,
                    str(slots + 2)], check=True, timeout=30)


class DockerMetadata:
    """Avoid starting a Docker CLI process for every ownership check."""
    def __init__(self):
        import httpx
        self.client = httpx.Client(transport=httpx.HTTPTransport(uds="/var/run/docker.sock"),
                                   base_url="http://localhost", timeout=20, trust_env=False)
        version = self.client.get("/version").raise_for_status().json()["ApiVersion"]
        if not re.fullmatch(r"[0-9]+[.][0-9]+", version):
            raise ValueError("unexpected engine version")
        self.prefix = "/v" + version

    def inspect(self, kind, name):
        if kind not in ("container", "volume", "image") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", name):
            raise ValueError("invalid object identity")
        path = f"{self.prefix}/{kind}s/{name}" + ("" if kind == "volume" else "/json")
        response = self.client.get(path)
        if response.status_code == 404:
            return None
        result = response.raise_for_status().json()
        if not isinstance(result, dict):
            raise ValueError("invalid engine response")
        return result


def validate_tool(role, value):
    validate_payload(value)
    config = value["config"]
    if (role not in TOOL_KINDS or config.get("interactive") or "interactor_profile_id" in config
            or (role == "compile") != (config["compile_language"] is not None)
            or (role == "render") != (value["runtime"] == "renderer")
            or config["memory_mb"] > (2048 if role == "compile" else 1024)
            or config["wall_seconds"] > 180
            or config["output_bytes"] > 128 * MIB
            or (role != "render" and config["export_files"])):
        raise ValueError("unsupported preparation request")
    if role == "render" and (config["export_files"] != ["statement.pdf"] or
            config["command"] != ["xelatex", "-no-shell-escape", "-halt-on-error",
                                  "-interaction=nonstopmode", "statement.tex"]):
        raise ValueError("invalid render command")
    return sum(len(entry["base64"]) // 4 * 3 for entry in value["files"].values())


class BuildCache:
    """Cache successes only, bounded by both bytes and count. No workspaces."""
    def __init__(self, limit=256 * MIB):
        self.limit = limit
        self.entries = OrderedDict()
        self.size = 0
        self.changed = threading.Condition()
        self.building = set()

    def get(self, role, value, revision, check, build):
        if role not in ("compile", "package-build"):
            return build(), False
        identity = [revision, role, value["config"], value["files"]]
        key = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).digest()
        # One producer per key. The slot limiter bounds distinct builds.
        with self.changed:
            while key in self.building:
                check()
                self.changed.wait(.2)
            check()
            cached = self.entries.get(key)
            if cached is None:
                self.building.add(key)
            else:
                self.entries.move_to_end(key)
        if cached is not None:
            return json.loads(cached), True
        try:
            result = build()
            check()
            if result["status"] == "ok" and result["exit_code"] == 0:
                data = json.dumps(result).encode()
                if len(data) <= self.limit:
                    with self.changed:
                        self.entries[key] = data
                        self.size += len(data)
                        while len(self.entries) > 128 or self.size > self.limit:
                            self.size -= len(self.entries.popitem(last=False)[1])
            return result, False
        finally:
            with self.changed:
                self.building.remove(key)
                self.changed.notify_all()


@contextmanager
def acquire(slot, check):
    while not slot.acquire(timeout=.2):
        check()
    try:
        check()
        yield
    finally:
        slot.release()


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        server = self.server
        started = time.monotonic()

        def check():
            if time.monotonic() - started > 1200:
                raise TimeoutError("job expired")
            if select.select([sock], [], [], 0)[0] and not sock.recv(1, socket.MSG_PEEK):
                raise ConnectionAbortedError("caller disconnected")

        try:
            sock.settimeout(.25)
            def handshake():
                if time.monotonic() - started > 5:
                    raise TimeoutError("handshake expired")
            header = receive(sock, 512, handshake)
            role = header["role"]
            require_ready(get_settings().work_dir)
            if role is None:
                send(sock, {"revision": server.revision}, 512)
                return
            if role not in TOOL_KINDS or header["revision"] != server.revision:
                raise ValueError("invalid role or revision")
            # Admit before reading large payloads. Leave capacity for validation
            # when many projects simultaneously request compilation.
            charge = header["reservation"]
            if type(charge) is not int or not MIB <= charge <= MEMORY_BUDGET_BYTES:
                raise ValueError("invalid memory reservation")
            monitor = server.monitor
            building = role in BUILDS
            with (
                monitor.track(role) as task,
                acquire(server.build_slots, check) if building else nullcontext(),
                monitor.held(task, build=True) if building else nullcontext(),
                acquire(server.slots, check),
                monitor.held(task),
                memory_budget(charge, check, capacity=server.memory_capacity),
            ):
                require_ready(get_settings().work_dir)
                monitor.stage(task, "receiving")
                send(sock, {"revision": server.revision}, 512)
                value = receive(sock, min(MAX_WIRE_BYTES, charge), check)
                total = validate_tool(role, value)
                if reservation(value) != charge:
                    raise ValueError("incorrect memory reservation")
                monitor.stage(task, "running")
                result, hit = server.cache.get(role, value, server.revision, check,
                    lambda: server.run_tool(value, total, check))
                monitor.stage(task, "sending")
                validate_result(result, value["config"])
                check()
                sock.settimeout(45)
                send(sock, {"id": value["operation_id"], "result": result}, MAX_WIRE_BYTES)
                LOG.info("role=%s cached=%s status=%s elapsed=%.3f", role, hit,
                         result["status"], time.monotonic()-started)
        except (ConnectionError, TimeoutError):
            LOG.info("preparation cancelled")
        except Exception as exc:
            LOG.error("preparation failed: %s", type(exc).__name__, exc_info=True)


class Worker(socketserver.ThreadingUnixStreamServer):
    request_queue_size = 64
    daemon_threads = False

    def __init__(self):
        settings = get_settings()
        if settings.execution_transport != "local" or settings.env == "production":
            raise RuntimeError("Only a separate, credential-free preparation service can run tools")
        if os.environ.get("EDITOR_TASKFS_POOL_UUID"):
            from .taskfs_docker import check_pool
            settings.work_dir.mkdir(exist_ok=True)
            check_pool(settings.work_dir.resolve(), create=False)
            if not settings.work_dir.parent.is_mount():
                raise RuntimeError("TaskFS storage must be mounted separately")
        recover()
        require_ready(settings.work_dir)
        if os.environ.get("EDITOR_TASKFS_POOL_UUID"):
            from .admission import WorkspaceSlots
            self.slots = WorkspaceSlots(settings.work_dir.parent, settings.preparation_slots)
            LOG.info("Disk permits %s preparation slots at startup", self.slots.available())
        else:
            self.slots = threading.BoundedSemaphore(settings.preparation_slots)
        sandbox = Sandbox()
        try:
            for image in (settings.runner_image, settings.render_image):
                sandbox.resolve_image(image)
            self.images = sandbox.images.copy()
            metadata = sandbox.taskfs_metadata()
            self.helper = metadata["taskfs_helper_image_id"]
            self.revision = hashlib.sha256(json.dumps([CATALOG_DIGEST, metadata,
                hashlib.sha256(Path(__file__).read_bytes()).hexdigest()], sort_keys=True).encode()).hexdigest()
        finally:
            sandbox.close()
        prepare_loop_devices(self.helper, settings.preparation_slots)
        self.build_slots = threading.BoundedSemaphore(settings.preparation_build_slots)
        self.memory_capacity = settings.preparation_memory_mib * MIB
        self.cache = BuildCache()
        self.monitor = Monitor(settings, self.slots)
        path = Path(SOCKET)
        if path.exists():
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise RuntimeError("unexpected preparation socket path")
            path.unlink()
        super().__init__(SOCKET, Handler)
        path.chmod(0o660)

    def run_tool(self, value, total, check):
        sandbox = Sandbox(check)
        try:
            sandbox.images.update(self.images)
            sandbox.taskfs_helper_image = self.helper
            image = sandbox.settings.render_image if value["runtime"] == "renderer" else sandbox.settings.runner_image
            return sandbox.run_container(value["config"], value["files"], image, total)
        finally:
            sandbox.close()


def main():
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    os.umask(0o007)
    from . import taskfs_docker
    metadata = DockerMetadata()
    taskfs_docker.metadata_reader = metadata.inspect
    with Worker() as server:
        def stop(*args):
            threading.Thread(target=server.shutdown).start()
        signal.signal(signal.SIGTERM, stop)
        settings = get_settings()
        LOG.info("preparation ready, slots=%s builds=%s memory_mib=%s", settings.preparation_slots,
                 settings.preparation_build_slots, settings.preparation_memory_mib)
        server.monitor.start()
        try:
            server.serve_forever()
        finally:
            server.monitor.stop.set()
    metadata.client.close()


if __name__ == "__main__":
    main()
