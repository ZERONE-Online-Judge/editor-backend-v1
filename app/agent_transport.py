from .judge_catalog import bundle_profile
"""Editor keeps orchestration and storage; all untrusted execution is queued."""
import hashlib
import json
import threading
import time
from types import SimpleNamespace
from uuid import uuid4
from . import core_judge
from .execution_protocol import (FORMAT, PROTOCOL, pack, validate_result, BATCH_PROTOCOL, BATCH_FORMAT,
    TOOL_KINDS, pack_batch, validate_batch_result, compiler_artifact_budget, MAX_WIRE_BYTES)
from .tool_coalescing import ToolCoalescer
from .sandbox import SandboxError
from .zoj import remote
from .judge_requests import request_with_retry


class AgentTransport:
    def __init__(self, sandbox, context):
        self.sandbox, self.context = sandbox, context
        self.user = SimpleNamespace(email=context["email"])
        self.records_lock = threading.Lock()
        self.records = []
        self.tool_revision = None
        from .config import get_settings
        if get_settings().preparation_enabled:
            from .preparation_rpc import request
            self.tool_revision = request(sandbox.check_cancelled)
        self.on_result = lambda record: None
        self.coalescer = ToolCoalescer(self._execute_tools, sandbox.check_cancelled)

    def execute(self, config, files, runtime, *, tool_kind=None):
        value = {"format": FORMAT, "operation_id": uuid4().hex, "job_kind": self.context["job_kind"],
                 "runtime": runtime, "config": config, "files": files,
                 **bundle_profile("editor-renderer-v2" if runtime == "renderer" else "editor-runtime-v2")}
        if self.tool_revision and tool_kind in TOOL_KINDS:
            from .preparation_rpc import request
            result = request(self.sandbox.check_cancelled, tool_kind, value, self.tool_revision)
            self._record({"id": value["operation_id"], "execution_revision": self.tool_revision},
                         result, runtime, tool_kind=tool_kind)
            return result
        if (tool_kind in TOOL_KINDS and self.context.get("tool_batch_protocol") == BATCH_PROTOCOL
                and core_judge.enabled()):
            return self.coalescer.submit({"tool_kind": tool_kind, "payload": value})
        result, task = self._execute_payload(value, pack(value), lambda result: validate_result(result, config), self.sandbox.check_cancelled)
        self._record(task, result, runtime)
        return result

    def _execute_tools(self, items, check):
        results = []
        while items:
            batch = None
            for size in range(len(items), 0, -1):
                first = items[0]['payload']
                candidate = {key: first[key] for key in ('job_kind', 'runtime', 'catalog_id', 'catalog_digest', 'runtime_profile_id')}
                candidate.update(format=BATCH_FORMAT, operation_id=uuid4().hex, items=items[:size])
                try:
                    content = pack_batch(candidate)
                    wire_cap = self.context.get("tool_batch_max_wire_bytes", MAX_WIRE_BYTES)
                    result_cap = self.context.get("tool_batch_max_result_bytes", MAX_WIRE_BYTES)
                    budget = sum(entry["payload"]["config"]["output_bytes"] + (
                        compiler_artifact_budget(entry["payload"]["config"]["compile_language"])
                        if entry["payload"]["config"]["compile_language"] is not None else 32 * 1024**2
                    ) for entry in candidate["items"])
                    # Base64 output/artifacts plus worst-case escaped Unicode artifact paths, logs and framing.
                    if len(content) > wire_cap or (budget + 2)//3*4 + size*32*1024**2 > result_cap:
                        continue
                    batch = candidate
                    break
                except ValueError:
                    continue
            if batch is None:
                value = items.pop(0)['payload']
                result, task = self._execute_payload(value, pack(value), lambda result: validate_result(result, value['config']), check)
                self._record(task, result, value['runtime'])
                results.append(result)
                continue
            result, task = self._execute_payload(batch, content, lambda result: validate_batch_result(result, batch), check, task_type=BATCH_PROTOCOL)
            # Validate the complete envelope before publishing any child's output.
            for expected, returned in zip(batch['items'], result['items']):
                child = returned['result']
                self._record(task, child, batch['runtime'], batch_id=batch['operation_id'],
                             operation_id=expected['payload']['operation_id'], tool_kind=expected['tool_kind'])
                results.append(child)
            items = items[len(batch['items']):]
        return results

    def _record(self, task, result, runtime, **extra):
        record = {"task_id": task['id'], "runtime": runtime, "node_name": task.get("node_name"),
                  "agent_version": task.get("agent_version"), "execution_revision": task.get("execution_revision"),
                  "status": result["status"], "cpu_ms": result.get("cpu_ms"), "wall_ms": result.get("wall_ms"),
                  "memory_kb": result.get("memory_kb"), **extra}
        with self.records_lock:
            self.records.append(record)
            self.records = self.records[-2000:]
        self.on_result(record)

    def _execute_payload(self, value, content, validate, check, *, task_type=PROTOCOL):
        sandbox = self.sandbox
        runtime = value["runtime"]
        path = sandbox.root / (value["operation_id"] + ".task.zip")
        intent = sandbox.root / (value["operation_id"] + ".task.intent")
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        task_id, done, attempted = None, False, False
        common = core_judge.enabled()
        try:
            check()
            intent.touch(mode=0o600)
            if task_type == BATCH_PROTOCOL:
                intent.write_text(json.dumps({"protocol": BATCH_PROTOCOL}))
            attempted = True
            if common:
                task = request_with_retry(core_judge.task_submit, path, digest, value["operation_id"], runtime,
                                          value["job_kind"], actor_account_id=self.context.get("actor_account_id"),
                                          check=check, **({"task_type": task_type, "command_count": len(value["items"])} if task_type != PROTOCOL else {}))
            else:
                task = request_with_retry(remote, "POST", "/api/editor/judge/tasks", self.user, path, digest,
                                          check=check)
            task_id = task["id"]
            while task["status"] in {"uploading", "waiting", "running", "preparing", "judging"}:
                check()
                if common:
                    time.sleep(0.5)
                    task = request_with_retry(core_judge.job, task_id, check=check)
                else:
                    task = request_with_retry(remote, "GET", "/api/editor/judge/tasks/" + task_id + "?wait_seconds=2",
                                              self.user, timeout=15, check=check)
            check()
            if task["status"] != "completed" or not isinstance(task.get("result"), dict):
                raise SandboxError(task.get("error") or "채점 에이전트가 실행을 완료하지 못했습니다.")
            result = validate(task["result"])
            done = True
            return result, task
        finally:
            stopped = not attempted
            if attempted and not done:
                try:
                    if common:
                        receipt = core_judge.cancel(task_id or value["operation_id"])
                        if task_type == BATCH_PROTOCOL and not core_judge.owner_authority_closed(receipt, task_id or value["operation_id"]):
                            raise SandboxError("묶음 실행의 취소 상태를 확인하지 못했습니다.")
                    else:
                        endpoint = "/api/editor/judge/tasks/" + task_id if task_id else "/api/editor/judge/task-operations/" + value["operation_id"]
                        remote("DELETE", endpoint, self.user, timeout=15)
                    stopped = True
                except Exception:
                    pass
            if done or stopped:
                if common:
                    from .judge_cache import release_task
                    release_task(digest)
                path.unlink(missing_ok=True)
                intent.unlink(missing_ok=True)
