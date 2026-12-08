"""Informational headroom from the same language policy sent to the judge."""
import math

from .judge_catalog import canonical_language, effective_limits
from .language_limits import exported_limits
from .expectations import expected_tag, matches

THRESHOLD_MS = 150


def effective_time_limit_ms(document, language):
    language = canonical_language(language)
    info = document["info"]
    override = exported_limits(document.get("language_resource_limits")).get(language)
    value = effective_limits(info["time_limit_ms"], info["memory_limit_mb"], language, override)["time_limit_ms"]
    # The native judge applies this same 0.1 second minimum.
    return max(100, value)


def annotate(case, time_limit_ms, *, expected_ac=True):
    result = dict(case)
    result.pop("time_limit_warning", None)
    native_limit = (case.get("timing_evidence") or {}).get("cpu_limit_ms")
    if finite_number(native_limit) and native_limit > 0:
        time_limit_ms = native_limit
    result["effective_time_limit_ms"] = time_limit_ms
    cpu = case.get("cpu_ms")
    if not expected_ac or case.get("verdict") != "AC" or not finite_number(cpu) or cpu < 0:
        return result
    remaining = time_limit_ms - cpu
    if remaining <= THRESHOLD_MS:
        result["time_limit_warning"] = {
            "code": "near_time_limit", "time_limit_ms": time_limit_ms,
            "cpu_ms": cpu, "remaining_ms": remaining, "threshold_ms": THRESHOLD_MS,
        }
    return result


def summarize(cases):
    return [{"testset": case["testset"], "index": case["index"], **case["time_limit_warning"]}
            for case in cases if "time_limit_warning" in case]


def finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def timeout_classification(case):
    """Warning heuristic over actual CPU-timeout evidence; never a judge limit.

    Source27 runs isolate with --extra-time=0. It exports no separate 1.10T
    hard budget: that is an observed kill time. Treat native CPU timeouts at
    least min(100ms, 10% of TL) beyond TL as robust for this warning only.
    Missing, wall/watchdog or inconsistent confirmation evidence is unknown.
    """
    evidence = case.get("timing_evidence") or {}
    initial, confirmation = evidence.get("initial_attempt"), evidence.get("confirmation_attempt")
    if initial is not None or confirmation is not None:
        if not isinstance(initial, dict) or not isinstance(confirmation, dict):
            return "unknown"
        if (evidence.get("confirmation_affinity") != "same_guest_cpu"
                or type(initial.get("guest_cpu")) is not int
                or initial.get("guest_cpu") != confirmation.get("guest_cpu")
                or type(initial.get("isolate_box_id")) is not int
                or initial.get("isolate_box_id") != confirmation.get("isolate_box_id")
                or confirmation.get("status") != "time_limit_exceeded"):
            return "unknown"
        evidence = confirmation
    cpu, limit = evidence.get("cpu_runtime_ms"), evidence.get("cpu_limit_ms")
    if (case.get("verdict") != "TLE" or evidence.get("timeout_origin") != "cpu"
            or not finite_number(cpu) or not finite_number(limit) or limit <= 0 or cpu < limit):
        return "unknown"
    boundary = min(100, limit * .1)
    return "robust_cpu_timeout" if cpu - limit >= boundary else "boundary"


def verification_warnings(document, source, selected, cases, *, complete=True):
    requested = {(name, test["index"]): test for name, tests in selected.items() for test in tests if test["index"] > 0}
    observed = {(case["testset"], case["index"]): case for case in cases
                if case.get("index", 0) > 0 and (case["testset"], case["index"]) in requested}
    partial = not complete or len(observed) != len(requested)
    warnings = []
    near = [case for case in observed.values() if "time_limit_warning" in case]
    if near and not partial:
        warnings.append({"code": "near_time_limit", "message": "시간 제한까지 여유가 150ms 이하인 AC가 있습니다. 실행 환경에 따라 TLE가 발생할 수 있습니다.",
                         "case_count": len(near), "threshold_ms": THRESHOLD_MS,
                         "minimum_remaining_ms": min(case["time_limit_warning"]["remaining_ms"] for case in near), "partial": partial})
    tle = []
    expected_wrong = []
    for coordinate, test in requested.items():
        tag, _ = expected_tag(source, coordinate[0], test.get("group", ""), document["testsets"])
        case = observed.get(coordinate)
        if tag == "TL" and case and case["verdict"] == "TLE":
            tle.append(case)
        # TO permits an all-AC run; it does not require detecting a wrong answer.
        if tag in {"WA", "TL", "ML", "RE", "PE", "RJ", "TM"}:
            expected_wrong.append((tag, case))
    classifications = [timeout_classification(case) for case in tle]
    if tle and not partial and all(value == "boundary" for value in classifications):
        final = [case["timing_evidence"].get("confirmation_attempt") or case["timing_evidence"] for case in tle]
        overshoots = [value["cpu_runtime_ms"] - value["cpu_limit_ms"] for value in final]
        warnings.append({"code": "boundary_tle", "message": "검출된 TLE가 모두 시간 제한 경계에 있습니다. 실행 환경에 따라 AC가 나올 수 있습니다.",
                         "tle_case_count": len(tle), "robust_cpu_timeout_count": 0,
                         "actual_tle_overshoot_min_ms": min(overshoots), "actual_tle_overshoot_max_ms": max(overshoots),
                         "classification_policy": "native_cpu_timeout_boundary_v1", "boundary_absolute_ms": 100,
                         "boundary_limit_fraction": .1, "partial": False})
    detected = sum(case is not None and case["verdict"] not in {"AC", "CE", "JUDGE_ERROR"}
                   and matches(tag, [case["verdict"]]) for tag, case in expected_wrong)
    if expected_wrong and not partial and observed and detected * 10 < len(observed):
        warnings.append({"code": "low_verdict_coverage", "message": "기대 오답을 검출한 테스트가 선택한 전체 테스트의 10% 미만입니다. 오답을 구분하는 테스트를 보강하세요.",
                         "detected_case_count": detected, "selected_case_count": len(requested),
                         "observed_case_count": len(observed), "coverage_percent": detected * 100 / len(observed),
                         "threshold_percent": 10, "partial": partial})
    return warnings
