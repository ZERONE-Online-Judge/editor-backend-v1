from .judge_catalog import bundle_profile
"""Editor keeps orchestration and storage; all untrusted execution is queued."""
import hashlib
import json
import threading
import time
from types import SimpleNamespace
from uuid import uuid4
from . import core_judge
from .execution_protocol import FORMAT, pack, validate_result
from .sandbox import SandboxError
from .zoj import remote
from .judge_requests import request_with_retry


class AgentTransport:
    def __init__(self, sandbox, context):
        self.sandbox, self.context = sandbox, context
        self.user = SimpleNamespace(email=context["email"])
        self.records_lock = threading.Lock()
        self.records = []
        self.on_result = lambda record: None

    def execute(self, config, files, runtime):
        sandbox = self.sandbox
        value = {"format": FORMAT, "operation_id": uuid4().hex, "job_kind": self.context["job_kind"],
                 "runtime": runtime, "config": config, "files": files,
                 **bundle_profile("editor-renderer-v2" if runtime == "renderer" else "editor-runtime-v2")}
        content = pack(value)
        path = sandbox.root / (value["operation_id"] + ".task.zip")
        intent = sandbox.root / (value["operation_id"] + ".task.intent")
        path.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        task_id, done, attempted = None, False, False
        common = core_judge.enabled()
        try:
            sandbox.check_cancelled()
            intent.touch(mode=0o600)
            attempted = True
            if common:
                task = request_with_retry(core_judge.task_submit, path, digest, value["operation_id"], runtime,
                                          value["job_kind"], actor_account_id=self.context.get("actor_account_id"),
                                          check=sandbox.check_cancelled)
            else:
                task = request_with_retry(remote, "POST", "/api/editor/judge/tasks", self.user, path, digest,
                                          check=sandbox.check_cancelled)
            task_id = task["id"]
            while task["status"] in {"uploading", "waiting", "running", "preparing", "judging"}:
                sandbox.check_cancelled()
                if common:
                    time.sleep(0.5)
                    task = request_with_retry(core_judge.job, task_id, check=sandbox.check_cancelled)
                else:
                    task = request_with_retry(remote, "GET", "/api/editor/judge/tasks/" + task_id + "?wait_seconds=2",
                                              self.user, timeout=15, check=sandbox.check_cancelled)
            sandbox.check_cancelled()
            if task["status"] != "completed" or not isinstance(task.get("result"), dict):
                raise SandboxError(task.get("error") or "채점 에이전트가 실행을 완료하지 못했습니다.")
            result = validate_result(task["result"], config)
            done = True
            record = {"task_id": task_id, "runtime": runtime, "node_name": task.get("node_name"),
                      "agent_version": task.get("agent_version"), "execution_revision": task.get("execution_revision"),
                      "status": result["status"], "cpu_ms": result.get("cpu_ms"), "wall_ms": result.get("wall_ms"), "memory_kb": result.get("memory_kb")}
            with self.records_lock:
                self.records.append(record)
                self.records = self.records[-2000:]
            self.on_result(record)
            return result
        finally:
            stopped = not attempted
            if attempted and not done:
                try:
                    if common:
                        core_judge.cancel(task_id or value["operation_id"])
                    else:
                        endpoint = "/api/editor/judge/tasks/" + task_id if task_id else "/api/editor/judge/task-operations/" + value["operation_id"]
                        remote("DELETE", endpoint, self.user, timeout=15)
                    stopped = True
                except Exception:
                    pass
            if done or stopped:
                path.unlink(missing_ok=True)
                intent.unlink(missing_ok=True)
