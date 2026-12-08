"""Produce Main output with the contest judge's compiler and resource policy."""
import threading
import copy
from collections import deque
from types import SimpleNamespace
from uuid import uuid4
from .db import SessionLocal, User
from .judge_bridge import run_batch, testcase_batches, judge_files
from .sandbox import SandboxError
from .storage import read_blob
from .tool_coalescing import ToolCoalescer
from . import parallel

PROTOCOL = "editor-reference-output-v1"
BATCH_PROTOCOL = "editor-reference-batch-v1"


def coalescer(pipeline):
    return ToolCoalescer(lambda items, check: _run_group(pipeline, items, check, batch=True),
                         pipeline.sandbox.check_cancelled, key=lambda item: item["name"])


def run(pipeline, name, content):
    item = {"name": name, "content": content}
    collector = getattr(pipeline, "reference_coalescer", None)
    if collector is not None:
        return collector.submit(item)
    return _run_group(pipeline, [item], pipeline.sandbox.check_cancelled)[0]


def _run_group(pipeline, items, check, *, batch=False):
    if not batch:
        return _run_reserved(pipeline, items, check, batch=False)
    paths, _ = judge_files(pipeline, items[0]["name"])
    required = parallel.memory_required(sum(len(item["content"]) for item in items)
        + sum(path.stat().st_size for path in paths.values()), len(items) * 128 * 1024**2)
    if required > parallel.MEMORY_BUDGET_BYTES and len(items) > 1:
        middle = len(items) // 2
        return (_run_group(pipeline, items[:middle], check, batch=True)
                + _run_group(pipeline, items[middle:], check, batch=True))
    # Caller raw content is bounded by prepare() fanout; all additional
    # blob/ZIP/result copies remain reserved through complete cohort validation.
    with parallel.memory_budget(required, check):
        return _run_reserved(pipeline, items, check, batch=True)


def _run_reserved(pipeline, items, check, *, batch=False):
    with SessionLocal() as db:
        user = db.get(User, pipeline.job.user_id)
        if user is None:
            raise SandboxError("실행 요청 계정을 찾을 수 없습니다.")
        identity = SimpleNamespace(email=user.email)
    name = items[0]["name"]
    proxy = SimpleNamespace(job=pipeline.job, doc=pipeline.doc,
                            sandbox=SimpleNamespace(root=pipeline.sandbox.root, check_cancelled=check),
                            blob=pipeline.blob, event=pipeline.event, reference_output=True,
                            reference_output_batch=batch, reference_batch_owner=batch,
                            actor_account_id=getattr(pipeline, "actor_account_id", None))
    tests = [{"index": index, "input_sha": pipeline.blob(item["content"]),
              "answer_sha": pipeline.blob(b""), "group": ""} for index, item in enumerate(items, 1)]
    pipeline.event(f"ZOJ 채점기로 Main 정답 생성 · {name}")
    # Preserve the original per-assignment archive limit; large inputs split,
    # with no reduction of a child's input or 128MiB output allowance.
    groups = deque(testcase_batches(proxy, name, tests) if batch else [tests])
    outputs, records = [], []
    while groups:
        group = groups.popleft()
        proxy.reference_output_batch = batch and len(group) > 1
        while not pipeline.stress_judge_budget.acquire(timeout=.2):
            check()
        try:
            check()
            record = run_batch(proxy, identity, name, pipeline.job.options["testset"], group,
                               "reference-" + uuid4().hex, threading.Event())
            check()
        finally:
            pipeline.stress_judge_budget.release()
        if (proxy.reference_output_batch and record["status"] == "system_error"
                and record.get("judge_message") == "reference_batch_capacity_unavailable"):
            midpoint = len(group) // 2
            groups.appendleft(group[midpoint:])
            groups.appendleft(group[:midpoint])
            continue
        if record["status"] == "compile_error":
            result = {"output": b"", "cpu_ms": None, "wall_ms": None, "memory_kb": None,
                      "stderr": record.get("compile_message") or record.get("judge_message") or "Main 컴파일에 실패했습니다."}
            outputs.extend(("CE", dict(result)) for _ in group)
            continue
        cases = record["cases"]
        if (len(cases) != len(group) or batch and [case.get("index") for case in cases] != [test["index"] for test in group]):
            raise SandboxError(record.get("judge_message") or "ZOJ 채점기가 요청한 Main 실행 결과를 반환하지 않았습니다.")
        for case in cases:
            if case.get("output_error"):
                raise SandboxError(case["output_error"])
            if case.get("output_truncated"):
                raise SandboxError("Main 출력이 보관 한도를 넘어 정답으로 저장할 수 없습니다. 일부 출력은 정답으로 반영하지 않습니다.")
            if case["verdict"] == "AC" and not case.get("actual_sha"):
                raise SandboxError("Main의 전체 출력이 확인되지 않아 정답을 저장하지 않았습니다.")
            result = {"output": read_blob(case["actual_sha"]) if case.get("actual_sha") else b"",
                      "cpu_ms": case["cpu_ms"], "wall_ms": case["wall_ms"], "memory_kb": case["memory_kb"],
                      "stderr": case["comment"], "judged_by_zoj": True}
            outputs.append((case["verdict"], result))
            records.append({"task_id": record["id"], "runtime": "reference", "batch_size": len(group),
                "node_name": record.get("node_name"), "agent_version": record.get("agent_version"),
                "status": {"AC":"ok", "TLE":"time-limit", "MLE":"memory-limit", "OLE":"output-limit"}.get(case["verdict"], case["verdict"]),
                "cpu_ms": case["cpu_ms"], "memory_kb": case["memory_kb"], "wall_ms": case["wall_ms"]})
    check()
    # Publish and return only after every child result and full output validates.
    with pipeline.result_lock:
        pipeline.result.setdefault("execution_runs", []).extend(records)
        pipeline.result["execution_runs"] = pipeline.result["execution_runs"][-2000:]
        pipeline.publish(copy.deepcopy(pipeline.result))
    return outputs
