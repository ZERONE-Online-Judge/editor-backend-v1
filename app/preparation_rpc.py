"""Bounded local protocol. Only the scheduler has the read-only socket mount."""
import json
import re
import socket
import struct
import time

from .execution_protocol import MAX_WIRE_BYTES, TOOL_KINDS, validate_result, compiler_artifact_budget
from .parallel import memory_required, MEMORY_BUDGET_BYTES
from .sandbox import SandboxError

SOCKET = "/run/zoj-preparation/worker.sock"
FRAME = struct.Struct("!I")
ERROR = "자료 준비 작업을 완료하지 못했습니다. 잠시 후 다시 시도하세요."


def receive(sock, limit, check):
    def read(size):
        data = bytearray(size)
        view = memoryview(data)
        while view:
            check()
            try:
                n = sock.recv_into(view)
            except socket.timeout:
                continue
            if not n:
                raise ConnectionError("incomplete frame")
            view = view[n:]
        return data

    size, = FRAME.unpack(read(FRAME.size))
    if not 0 < size <= limit:
        raise ValueError("invalid frame length")
    return json.loads(read(size))


def send(sock, message, limit):
    data = json.dumps(message, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()
    if len(data) > limit:
        raise ValueError("frame too large")
    sock.sendall(FRAME.pack(len(data)))
    sock.sendall(data)


def reservation(value):
    """Book transport copies, child memory and helper overhead before upload."""
    config = value["config"]
    total = sum(len(entry["base64"]) // 4 * 3 for entry in value["files"].values())
    artifacts = compiler_artifact_budget(config["compile_language"]) if config["compile_language"] else 32 * 1024**2
    charge = memory_required(total, config["output_bytes"], artifacts)
    charge += (config["memory_mb"] + 512) * 1024**2
    return min(charge, MEMORY_BUDGET_BYTES)


def request(check, role=None, value=None, revision=None):
    """A missing or failed worker never redirects work to a shared agent."""
    check()
    deadline = time.monotonic() + (10 if role is None else 1200)

    def wait():
        check()
        if time.monotonic() > deadline:
            raise TimeoutError("preparation deadline")

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(4)
            sock.connect(SOCKET)
            send(sock, {"role": role, "revision": revision,
                        "reservation": reservation(value) if role else 0}, 512)
            sock.settimeout(.2)
            header = receive(sock, 512, wait)
            actual = header.get("revision")
            if not isinstance(actual, str) or not re.fullmatch("[a-f0-9]{64}", actual):
                raise ValueError("invalid revision")
            if role is None:
                return actual
            if role not in TOOL_KINDS or actual != revision:
                raise ValueError("preparation revision changed")
            sock.settimeout(45)
            send(sock, value, MAX_WIRE_BYTES)
            sock.settimeout(.2)
            reply = receive(sock, MAX_WIRE_BYTES, wait)
            if reply.get("id") != value["operation_id"]:
                raise ValueError("result mismatch")
            return validate_result(reply["result"], value["config"])
    except (OSError, KeyError, ValueError, AttributeError, TypeError) as exc:
        check()
        raise SandboxError(ERROR) from exc
