from .judge_catalog import ACTIVE_LANGUAGES, LEGACY_LANGUAGES, canonical_language, language_label, assignment_profile, runtime_profile_id, CATALOG_ID, CATALOG_DIGEST
"""Final solution verification and preparation on authorized judge agents."""
import base64
import hashlib
import json
import tempfile
import time
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException
from . import core_judge, judge_cache
from .auth import current_user
from .config import get_settings
from .domain import case_order, expanded_tests
from .db import SessionLocal, User, Job, now, session_dependency
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from .execution_limits import public_limits
from .domain import fail
from .parallel import execution_budget
from .sandbox import SandboxError, VENDOR
from .storage import read_blob, blob_path
from .invocation_scope import selected_testsets
from .language_limits import exported_limits
from .zoj import remote
from .judge_requests import request_with_retry
from .scoring import score_results

router = APIRouter(prefix="/api", tags=["judge environment"])
LANGUAGES = {language: canonical_language(language) for language in LEGACY_LANGUAGES}
VERDICTS = {"accepted": "AC", "wrong_answer": "WA", "compile_error": "CE", "runtime_error": "RE",
            "time_limit_exceeded": "TLE", "memory_limit_exceeded": "MLE", "output_limit_exceeded": "OLE",
            "system_error": "JUDGE_ERROR", "cancelled": "JUDGE_ERROR"}
ACTIVE = {"uploading", "waiting", "preparing", "judging"}


def capabilities(user):
    if core_judge.enabled():
        runtime = core_judge.request("GET", "/capabilities", timeout=15)
        if (runtime.get("catalog_id"), runtime.get("catalog_digest")) != (CATALOG_ID, CATALOG_DIGEST):
            fail("runtime_catalog_mismatch", "새 채점 언어 환경이 준비되지 않았습니다.", 503)
        return {
            **runtime, "backend": "zoj", "execution": runtime,
            "full_suite_protocol": "editor-judge-full-v1",
            "subtask_protocol": "zoj-judge-subtasks-v1",
            "reference_output_protocol": "editor-reference-output-v1",
            "languages": list(ACTIVE_LANGUAGES), "standard_io_only": True,
        }
    result = remote("GET", "/api/editor/judge/capabilities", user, timeout=15)
    if result.get("backend") != "zoj" or not isinstance(result.get("runtime_revision"), str):
        fail("judge_protocol_invalid", "ZOJ 채점 연결의 응답 형식이 올바르지 않습니다.", 502)
    if (result.get("catalog_id"), result.get("catalog_digest")) != (CATALOG_ID, CATALOG_DIGEST):
        fail("runtime_catalog_mismatch", "새 채점 언어 환경이 준비되지 않았습니다.", 503)
    return result


@router.get("/execution-environment")
def environment(user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    settings = get_settings()
    result = {"default_backend": "zoj", "zoj_configured": bool(settings.zoj_api_url or core_judge.enabled()), "zoj": None, "execution_transport": settings.execution_transport}
    result["limits"] = public_limits(settings)
    counts = dict(db.execute(select(Job.status, func.count()).where(Job.status.in_(["running", "queued"])).group_by(Job.status)).all())
    result["capacity"] = {"running_jobs": counts.get("running", 0), "queued_jobs": counts.get("queued", 0)}
    result["updated_at"] = now()
    if settings.zoj_api_url or core_judge.enabled():
        try:
            result["zoj"] = capabilities(user)
        except HTTPException as error:
            result["error"] = error.detail.get("message", "ZOJ 채점 환경을 확인하지 못했습니다.")
    return result


def interactor_issues(doc):
    if not doc["info"].get("interactive"):
        return []
    name = doc.get("interactor")
    actor = doc["files"].get(name)
    if not actor or actor.get("kind") != "source" or name in {doc["checker"], doc.get("validator"), "testlib.h"}:
        return ["검사기·입력 검증기와 구분되는 Interactor 소스 파일을 지정하세요."]
    if actor.get("language") not in LANGUAGES:
        return ["Interactor의 실행 언어를 지원하는 버전으로 설정하세요."]
    return []


def compatible(doc, options, kind):
    info = doc["info"]
    issues = interactor_issues(doc)
    if info["input_file"] != "stdin" or info["output_file"] != "stdout":
        issues.append("파일 입출력 대신 표준 입출력을 선택하세요.")
    if info.get("checker_percent"):
        issues.append("Checker 백분율 점수는 ZOJ 실제 채점에서 지원하지 않습니다. 테스트·그룹의 고정 배점을 사용하세요.")
    if not 100 <= info["time_limit_ms"] <= 15000 or not 4 <= info["memory_limit_mb"] <= 1024:
        issues.append("ZOJ 문제 기본 제한 범위는 100~15,000ms, 4~1,024MiB입니다.")
    if any(f.get("compile_with_solution") for f in doc["files"].values()):
        issues.append("ZOJ 실제 채점은 grader 결합 풀이를 지원하지 않습니다.")
    if any(f.get("resource_policy") for f in doc["files"].values()):
        issues.append("ZOJ 실제 채점은 언어·대상별 리소스 정책을 지원하지 않습니다.")
    unsupported = []
    selected = list(doc["solutions"]) if kind == "package" else options["solutions"] or list(doc["solutions"])
    if kind == "stress":
        selected = list(dict.fromkeys([options["reference"] or next((name for name,source in doc["solutions"].items() if source["tag"] == "MA"), ""), *options["candidates"]]))
    labels = {key: language_label(canonical_language(key)) for key in LEGACY_LANGUAGES}
    for name in dict.fromkeys(selected):
        s = doc["solutions"][name]
        if s["tag"] == "NR":
            continue
        if s["language"] not in LANGUAGES:
            unsupported.append({"name":name,"language":s["language"],"label":labels.get(s["language"],s["language"])})
        if s["tag"] == "PE" or "PE" in s.get("extra_tags", {}).values() or any("PE" in tags.values() for tags in s.get("group_tags", {}).values()):
            issues.append(f"{name}: ZOJ 실제 채점은 PE 기대 판정을 지원하지 않습니다.")
    unsupported_checker = None
    checker = doc["files"].get(doc["checker"])
    if checker and checker["language"] not in LANGUAGES:
        label = labels.get(checker["language"], checker["language"])
        unsupported_checker = {"name": doc["checker"], "language": checker["language"], "label": label,
            "supported_languages": [labels[key] for key in ACTIVE_LANGUAGES]}
        issues.append(f"Checker {doc['checker']}의 현재 언어는 {label}입니다. 지원 언어 표에 있는 현재 언어를 선택해 주세요.")
    if unsupported or issues:
        issues = list(dict.fromkeys(issues))
        if unsupported_checker and not unsupported and len(issues) == 1:
            message = f"Checker {unsupported_checker['name']}의 {unsupported_checker['label']} 설정으로는 ZOJ 실제 채점을 시작할 수 없습니다."
        else:
            message = f"풀이 {len(unsupported)}개의 언어 표준이 ZOJ 실제 채점기와 호환되지 않습니다." if unsupported else "선택한 문제 설정은 ZOJ 실제 채점기에서 지원하지 않습니다."
        guidance = []
        if unsupported_checker:
            guidance.append("‘Checker 파일 언어 설정’에서 해당 파일의 언어를 지원 표준으로 변경하고 저장한 뒤 검증을 다시 시작하세요. 코드를 해당 표준으로 컴파일할 수 있는지도 확인하세요.")
        if unsupported:
            guidance.append("‘풀이 언어 설정’에서 지원하지 않는 풀이의 언어를 변경하세요.")
        guidance.append("지원하는 언어·문제 설정으로 수정한 뒤 검증하세요. 언어 표준을 자동으로 바꾸지 않습니다.")
        fail("judge_incompatible", message, 400, issues=issues, unsupported_solutions=unsupported,
             unsupported_checker=unsupported_checker,
             supported_languages=[{"language":key,"label":labels[key]} for key in ACTIVE_LANGUAGES],
             guidance=" ".join(guidance),
             suggested_backend="zoj")


# Keep requests bounded even when a suite contains hundreds of large cases.
MAX_JUDGE_ARCHIVE_BYTES = 512 * 1024**2
MAX_JUDGE_CONTENT_BYTES = 512 * 1024**2 - 4 * 1024**2


def judge_files(pipeline, name):
    source = pipeline.doc["solutions"][name]
    blobs,resources = checker_files(pipeline.doc)
    if pipeline.doc["info"].get("interactive"):
        if getattr(pipeline, "reference_output", False) or interactor_issues(pipeline.doc):
            raise SandboxError("인터랙티브 채점에 필요한 Interactor를 확인하세요.")
        actor_name = pipeline.doc["interactor"]
        actor = pipeline.doc["files"][actor_name]
        language = canonical_language(actor["language"])
        blobs[actor["sha256"]] = blob_path(actor["sha256"])
        resources.append({"name": actor_name, "role": "interactor", "sha256": actor["sha256"],
                          "source_language": language, "runtime_profile_id": runtime_profile_id(language)})
    blobs[source['sha256']] = blob_path(source['sha256'])
    return blobs,resources


def checker_files(doc):
    blobs = {}
    resources, resource_names = [], set()
    def resource(filename, path, role, language=None):
        with path.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        blobs[sha] = path
        resources.append({"name": filename, "role": role, "sha256": sha, **({"source_language": canonical_language(language), "runtime_profile_id": runtime_profile_id(canonical_language(language))} if language else {})})
        resource_names.add(filename)
    checker = doc["checker"]
    if checker.startswith("std::"):
        filename = checker.removeprefix("std::") + ".cpp"
        checker_name = "std-" + filename
        while checker_name in doc["files"]:
            checker_name = "_" + checker_name
        resource(checker_name, VENDOR / filename, "checker", "cpp17")
    else:
        resource(checker, blob_path(doc["files"][checker]["sha256"]), "checker", doc["files"][checker]["language"])
    resource("testlib.h", VENDOR / "testlib.h", "package-resource")
    from .resources import tool_files
    for filename, f in tool_files(doc).items():
        if (f["kind"] == "resource" or f["kind"] == "aux" and f.get("attach_to_build") is not False) and filename not in resource_names:
            resource(filename, blob_path(f["sha256"]), "package-resource")
    return blobs, resources


def testcase_batches(pipeline, name, tests):
    base, _ = judge_files(pipeline, name)
    base_size = sum(path.stat().st_size for path in base.values())
    limit = MAX_JUDGE_CONTENT_BYTES
    known, size, batch = set(base), base_size, []
    for test in tests:
        hashes = {test["input_sha"], test["answer_sha"]}
        extra = sum(blob_path(sha).stat().st_size for sha in hashes - known)
        if batch and size + extra > limit:
            yield batch
            known, size, batch = set(base), base_size, []
            extra = sum(blob_path(sha).stat().st_size for sha in hashes - known)
        if size + extra > limit:
            raise SandboxError("테스트 하나와 공용 실행 자료의 합계가 채점 묶음 한도를 초과합니다. 불필요한 실행 리소스를 제외하세요.")
        known.update(hashes)
        size += extra
        batch.append(test)
    if batch:
        yield batch


def wire_tests(tests):
    # The receiver executes numeric indexes in order. Use request-local
    # positions for reordered batches, then restore Editor identities.
    indices = [test["index"] for test in tests]
    return dict(zip(indices if indices == sorted(indices) else range(1, len(tests) + 1), tests))


def archive(pipeline, name, set_name, tests, attempt):
    source = pipeline.doc["solutions"][name]
    blobs, resources = judge_files(pipeline, name)
    cases = []
    for wire_index, t in wire_tests(tests).items():
        for sha in (t["input_sha"], t["answer_sha"]):
            blobs[sha] = blob_path(sha)
        cases.append({"index": wire_index, "input_sha": t["input_sha"], "answer_sha": t["answer_sha"]})
    if sum(path.stat().st_size for path in blobs.values()) > MAX_JUDGE_CONTENT_BYTES:
        raise SandboxError("ZOJ 채점 묶음의 원본 자료 한도를 초과했습니다.")
    operation = hashlib.sha256(json.dumps([pipeline.job.id, name, set_name, [t["index"] for t in tests], attempt], separators=(",", ":")).encode()).hexdigest()[:32]
    manifest = {"format": "zoj-editor-judge-v1", **assignment_profile(LANGUAGES[source["language"]]), "operation_id": operation,
                "collect_all_results": True,
                "project_id": pipeline.job.problem_id, "context_hash": pipeline.job.document_hash,
                "source": {"name": name, "language": LANGUAGES[source["language"]], "sha256": source["sha256"]},
                "time_limit_ms": pipeline.doc["info"]["time_limit_ms"], "memory_limit_mb": pipeline.doc["info"]["memory_limit_mb"],
                "language_resource_limits": exported_limits(pipeline.doc.get("language_resource_limits")),
                "resources": resources, "testcases": cases}
    if pipeline.doc["info"]["points_enabled"] and not getattr(pipeline, "reference_output", False):
        manifest["scoring_mode"] = "ioi"
    if getattr(pipeline, "reference_output", False):
        manifest["reference_output"] = True
        if getattr(pipeline, "reference_output_batch", False):
            manifest["reference_output_batch"] = True
    path = pipeline.sandbox.root / (operation + ".judge.zip")
    try:
        if get_settings().judge_cache_enabled and core_judge.enabled():
            try:
                manifest["editor_bundle"] = judge_cache.prepare(manifest, blobs, pipeline.doc["info"].get("name"))
            except (OSError, ValueError) as exc:
                raise SandboxError("에디터 채점 캐시를 준비하지 못했습니다. 저장 공간과 파일을 확인해 주세요.") from exc
            # Only the submitted program and shared checker compiler inputs go to Core.
            inline = {source["sha256"]}
            compiler_files = [r for r in resources if r["role"] != "interactor"]
            if (pipeline.doc["checker"].startswith("std::") and len(compiler_files) == 2
                    and not manifest.get("reference_output")):
                inline.update(r["sha256"] for r in compiler_files)
            blobs = {sha: blobs[sha] for sha in inline}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            entry = zipfile.ZipInfo("manifest.json", date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(entry, json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
            for sha, content_path in sorted(blobs.items()):
                entry = zipfile.ZipInfo("blobs/" + sha, date_time=(1980, 1, 1, 0, 0, 0))
                entry.compress_type = zipfile.ZIP_DEFLATED
                with content_path.open("rb") as source_file, z.open(entry, "w", force_zip64=True) as destination:
                    import shutil
                    shutil.copyfileobj(source_file, destination, 1024**2)
        if path.stat().st_size > min(get_settings().max_archive_bytes, MAX_JUDGE_ARCHIVE_BYTES):
            raise SandboxError("ZOJ 채점 자료는 묶음당 ZIP 512MiB 이하여야 합니다.")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return path, digest
    except BaseException:
        if "editor_bundle" in manifest:
            judge_cache.release(operation)
        path.unlink(missing_ok=True)
        raise


def run_batch(pipeline, user, name, set_name, tests, attempt, cancellation):
    path, digest = archive(pipeline, name, set_name, tests, attempt)
    endpoint = "/api/editor/judge/runs"
    run_id = None
    done = False
    attempted = False
    common = core_judge.enabled()
    guarded = getattr(pipeline, "reference_batch_owner", False)
    intent = path.with_suffix(".intent")
    def check():
        pipeline.sandbox.check_cancelled()
        if cancellation.is_set():
            raise SandboxError("다른 풀이 검증이 실패하여 함께 실행하던 작업을 중단했습니다.")

    def request(method, endpoint, *args, **kwargs):
        return request_with_retry(remote, method, endpoint, user, *args, check=check,
            on_wait=lambda: pipeline.event(f"ZOJ 연결 대기 · {name} / {set_name} · 같은 요청을 재시도합니다."), **kwargs)

    try:
        check()
        if guarded:
            if not common:
                raise SandboxError("정답 생성 묶음의 공용 채점 연결을 확인하지 못했습니다.")
            intent.touch(mode=0o600)
            intent.write_text(json.dumps({"protocol": "editor-reference-batch-v1"}))
        attempted = True
        if common:
            run = request_with_retry(core_judge.snapshot_submit, path,
                                     actor_account_id=getattr(pipeline, "actor_account_id", None), check=check)
        else:
            run = request("POST", endpoint, path, digest)
        run_id = run["id"]
        last_progress = None
        while run["status"] in ACTIVE:
            check()
            progress = (run["status"], run["progress_current"], run["progress_total"], run.get("progress_phase"))
            if progress != last_progress:
                phase = "시간 초과 재확인 중" if run.get("progress_phase") == "tle_confirmation" else "ZOJ 채점"
                pipeline.event(f"{phase} · {name} / {set_name} · {run['progress_current']}/{run['progress_total']}", node=run.get("node_name"), judge_run_id=run_id)
                last_progress = progress
            if getattr(pipeline, "verification", None):
                pipeline.verification.batch(name, set_name, observed_cases(pipeline, user, set_name, tests, run))
            time.sleep(1)
            if common:
                run = core_judge.verification_run(request_with_retry(core_judge.job, run_id, check=check))
            else:
                run = request("GET", "/api/editor/judge/runs/" + run_id, timeout=15)
        pipeline.sandbox.check_cancelled()
        if run["status"] not in VERDICTS or not run.get("result"):
            raise SandboxError("ZOJ 채점기가 최종 판정을 반환하지 않았습니다.")
        done = True
        rows = observed_cases(pipeline, user, set_name, tests, run)
        result = run["result"]
        if common and "full_suite_complete" not in result:
            # Core stores individual case evidence. observed_cases has already
            # checked that every returned index is unique and was requested.
            result = {**result, "full_suite_complete": (
                run["status"] not in {"compile_error", "system_error", "cancelled"}
                and len(rows) == len(tests)
            )}
        return {"id": run_id, "testset": set_name, "status": run["status"], "node_name": run.get("node_name"),
                "agent_version": run.get("agent_version"), "runtime_revision": run["runtime_revision"],
                "testcase_count": len(tests), **result, "cases": rows}
    finally:
        stopped = not attempted
        if attempted and not done:
            try:
                endpoint = "/api/editor/judge/runs/" + run_id if run_id else "/api/editor/judge/run-operations/" + path.stem
                if common:
                    operation = run_id or path.name.split(".", 1)[0]
                    receipt = core_judge.cancel(operation)
                    stopped = not guarded or core_judge.owner_authority_closed(receipt, operation)
                else:
                    remote("DELETE", endpoint, user, timeout=15)
                    stopped = True
            except Exception:
                pass
        if common and get_settings().judge_cache_enabled and (done or stopped):
            judge_cache.release(path.name.split(".", 1)[0])
        if not guarded or done or stopped:
            path.unlink(missing_ok=True)
            intent.unlink(missing_ok=True)


def observed_cases(pipeline, user, set_name, tests, run):
    lookup = wire_tests(tests)
    result = []
    seen = set()
    cache = getattr(pipeline, "judge_outputs", None)
    if cache is None:
        cache = pipeline.judge_outputs = {}
    evidence = (run.get("result") or {}).get("testcase_results") or run.get("testcase_results") or []
    for record in evidence:
        index = record["index"]
        if index not in lookup or index in seen or record["final_status"] not in VERDICTS:
            raise SandboxError("ZOJ 채점기의 개별 테스트 결과가 요청 범위와 다릅니다.")
        seen.add(index)
        test = lookup[index]
        actual_sha = None
        output_error = None
        if record.get("output_available"):
            key = (run["id"], index, record["output_sha256"])
            if key not in cache:
                try:
                    if core_judge.enabled():
                        content = base64.b64decode(record["output_base64"], validate=True)
                    else:
                        output = remote("GET", f"/api/editor/judge/runs/{run['id']}/testcases/{index}/output", user, timeout=15)
                        content = base64.b64decode(output["base64"], validate=True)
                    if len(content) != record["output_size"] or hashlib.sha256(content).hexdigest() != record["output_sha256"]:
                        raise ValueError("Output checksum mismatch")
                    cache[key] = pipeline.blob(content)
                except (HTTPException, ValueError, KeyError):
                    output_error = "실제 출력 파일을 가져오지 못했습니다. 원본 채점 기록은 유지됩니다."
            actual_sha = cache.get(key)
        timing_keys = ("timeout_origin", "cpu_runtime_ms", "cpu_limit_ms", "wall_runtime_ms", "wall_limit_ms",
                       "attempts", "retry_reason", "initial_attempt", "confirmation_attempt", "confirmation_affinity")
        result.append({"testset": set_name, "index": test["index"], "verdict": VERDICTS[record["final_status"]],
                       "timing_evidence": {key: record[key] for key in timing_keys if key in record},
                       "cpu_ms": record.get("runtime_ms"), "wall_ms": None, "memory_kb": record.get("memory_kb"),
                       "comment": record.get("judge_message", ""), "group": test.get("group", ""),
                       "score": test.get("points", 0) if record["final_status"] == "accepted" else 0,
                       "max_score": test.get("points", 0),
                       "input_sha": test["input_sha"], "answer_sha": test["answer_sha"], "actual_sha": actual_sha,
                       "output_truncated": record.get("output_truncated", False), "output_size": record.get("output_size"),
                       "output_total_bytes": record.get("output_total_bytes"), "output_error": output_error})
    ranks = {test["index"]: rank for rank, test in enumerate(tests)}
    return sorted(result, key=lambda case: ranks[case["index"]])


def verify_solution(pipeline, user, name, cancellation):
    from .expectations import expected_tag, evaluate
    from .time_limit_warning import annotate, effective_time_limit_ms, summarize, verification_warnings
    source = pipeline.doc["solutions"][name]
    if source["tag"] == "NR":
        return {"name": name, "tag": "NR", "matched": True, "cases": [], "skipped": True, "judge_runs": []}
    cases, records = [], []
    selected_for_warning = {}
    time_limit_ms = effective_time_limit_ms(pipeline.doc, LANGUAGES[source["language"]])
    complete = True
    sets = selected_testsets(pipeline.doc, pipeline.job.options, pipeline.job.kind)
    for set_name, tests in pipeline.result["testsets"].items():
        if set_name not in sets:
            continue
        remaining = [t for t in tests if (pipeline.job.kind == "package" or not pipeline.job.options["test_indices"] or t["index"] in pipeline.job.options["test_indices"]) and expected_tag(source, set_name, t.get("group", ""), pipeline.doc["testsets"])[0] != "NR"]
        selected_for_warning[set_name] = remaining
        for batch in testcase_batches(pipeline, name, remaining):
            record = run_batch(pipeline, user, name, set_name, batch, 0, cancellation)
            records.append({key: value for key, value in record.items() if key not in {"cases", "testcase_results"}})
            verdict = VERDICTS[record["status"]]
            observed = [annotate(case, time_limit_ms, expected_ac=expected_tag(source, set_name,
                        case.get("group", ""), pipeline.doc["testsets"])[0] in {"MA", "OK"}) for case in record.get("cases", [])]
            set_complete = bool(record.get("full_suite_complete")) and {case["index"] for case in observed} == {test["index"] for test in batch}
            complete = complete and set_complete
            cases.extend(observed)
            if not set_complete and verdict in {"CE", "JUDGE_ERROR"}:
                cases.append({"testset": set_name, "index": 0, "verdict": verdict,
                              "cpu_ms": None, "wall_ms": None, "memory_kb": None,
                              "comment": record.get("compile_message") or record.get("judge_message") or "",
                              "input_sha": "", "answer_sha": "", "actual_sha": None})
            elif not set_complete:
                raise SandboxError("ZOJ 채점기가 전체 테스트의 개별 결과를 반환하지 않았습니다. 전체 검증 지원 채점기와 서버 버전을 확인하세요.")
            if getattr(pipeline, "verification", None):
                pipeline.verification.batch(name, set_name, observed, records[-1])
    verdicts = [c["verdict"] for c in cases]
    expectations = evaluate(pipeline.doc, source, pipeline.result["testsets"], cases)
    # Preserve the original complete testset scope, even when a request chose
    # a few test indexes or an NR group. A partial run has no full-problem score.
    score_scope = {set_name: expanded_tests(pipeline.doc["testsets"][set_name]) for set_name in sets}
    return {"name": name, "tag": source["tag"], **expectations, "matched": complete and expectations["matched"],
            "cases": sorted(cases, key=case_order(pipeline.doc)), "skipped": False,
            "complete": complete, "judge_runs": records, "warnings": summarize(cases),
            "verification_warnings": verification_warnings(pipeline.doc, source, selected_for_warning, cases, complete=complete),
            **score_results(pipeline.doc, score_scope, cases)}


def verify(pipeline):
    compatible(pipeline.doc, pipeline.job.options, pipeline.job.kind)
    selected = list(dict.fromkeys(list(pipeline.doc["solutions"]) if pipeline.job.kind == "package" else pipeline.job.options["solutions"] or list(pipeline.doc["solutions"])))
    with SessionLocal() as db:
        account = db.get(User, pipeline.job.user_id)
        if not account:
            raise SandboxError("검증 요청 계정을 찾을 수 없습니다.")
        user = SimpleNamespace(email=account.email)
    cancellation = threading.Event()
    pipeline.judge_outputs = {}
    def limited(name):
        if getattr(pipeline, "verification", None):
            pipeline.verification.started(name)
        with execution_budget(get_settings().execution_concurrency, pipeline.sandbox.check_cancelled):
            return verify_solution(pipeline, user, name, cancellation)
    with ThreadPoolExecutor(max_workers=get_settings().judge_concurrency) as pool:
        futures = {pool.submit(limited, name): name for name in selected}
        try:
            for future in as_completed(futures):
                result = future.result()
                with pipeline.result_lock:
                    pipeline.verification.finish_solution(result)
        except Exception:
            cancellation.set()
            for future in futures:
                future.cancel()
            raise
    mismatches = [s["name"] for s in pipeline.result["solutions"] if not s["matched"]]
    pipeline.result["verified"] = not mismatches and all(s.get("expectations_complete", True) for s in pipeline.result["solutions"])
    pipeline.result["mismatches"] = mismatches
    pipeline.verification.finish()
    pipeline.event("ZOJ 채점기 검증 완료" if not mismatches else "ZOJ 판정이 기대와 다르거나 전체 검증을 완료하지 못한 풀이가 있습니다.")
