from .judge_catalog import bundle_profile, CATALOG_CAPABILITY
"""Send immutable Editor execution work directly to Core Judge."""
import base64
import hashlib
import ssl
from uuid import UUID

import httpx
from fastapi import HTTPException

from .config import get_settings


def enabled():
    return bool(getattr(get_settings(), "core_judge_api_url", ""))


def request(method, path, *, package=None, payload=None, timeout=120, raw=False, actor_account_id=None):
    settings = get_settings()
    if not enabled() or not settings.core_judge_token:
        raise HTTPException(503, {"message": "공용 채점 연결이 설정되지 않았습니다."})
    headers = {"Authorization": f"Bearer {settings.core_judge_token.get_secret_value()}"}
    if actor_account_id:
        try:
            headers["X-ZOJ-Actor-Account-Id"] = str(UUID(actor_account_id))
        except ValueError:
            # A missing account link must not prevent the job from running.
            pass
    url = settings.core_judge_api_url.rstrip("/") + "/judge/v1/editor" + path
    try:
        verify = (ssl.create_default_context(cafile=settings.core_judge_ca_file)
                  if settings.core_judge_ca_file else True)
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 5)), verify=verify,
                          trust_env=False, follow_redirects=False) as client:
            if package is not None:
                with package.open("rb") as source:
                    response = client.request(method, url, headers={**headers, "Content-Type": "application/zip"}, content=source)
            else:
                response = client.request(method, url, headers=headers, json=payload)
        if response.status_code in (404, 409, 422, 429):
            raise HTTPException(response.status_code, {"message": "공용 채점 요청을 처리할 수 없습니다."})
        if not response.is_success:
            raise ValueError("Judge rejected request")
        if response.status_code == 204:
            return None
        value = response.json()
        if not raw and not isinstance(value, dict):
            raise ValueError("Invalid Core Judge response envelope")
        return value if raw else value["data"]
    except (OSError, httpx.HTTPError, KeyError, ValueError) as error:
        raise HTTPException(503, {"message": "공용 채점기에 연결할 수 없습니다."}) from error


def task_submit(path, digest, operation_id, runtime, kind, *, actor_account_id=None, task_type="editor-execute-v1", command_count=None):
    if task_type not in {"editor-execute-v1", "editor-tool-batch-v1"}:
        raise ValueError("Unsupported Editor task type")
    if get_settings().judge_cache_enabled:
        from .judge_cache import publish_task
        publish_task(path, digest)
        prefix = "editor-task://"
    else:
        request("PUT", "/artifacts/" + digest, package=path, raw=True)
        prefix = "artifact://"
    return request("POST", "/jobs", actor_account_id=actor_account_id, payload={
        "id": operation_id,
        "assignment": {**bundle_profile("editor-renderer-v2" if runtime == "renderer" else "editor-runtime-v2"), "task_type": task_type, "submission": {"submission_id": operation_id,
                        "submission_kind": "editor_execution"}, "input_url": prefix + digest,
                        "input_sha256": digest, "runtime": runtime,
                        **({"command_count": command_count} if task_type == "editor-tool-batch-v1" and command_count is not None else {})},
        "required_capabilities": sorted({"editor-execute-v1", "editor-zoj-runtime-v1", CATALOG_CAPABILITY, task_type}),
        "queue": "bulk" if kind == "stress" else "normal",
    })


def job(job_id):
    value = request("GET", "/jobs/" + job_id, timeout=15)
    if value.get("result") is None and value.get("result_available"):
        value["result"] = request("GET", "/jobs/" + job_id + "/result", raw=True).get("result")
    return value


def owner_authority_closed(receipt, operation):
    """Core authority/terminal acknowledgement, not proof of remote child drain."""
    return (isinstance(receipt, dict) and receipt.get("id") == operation
            and receipt.get("status") in {"cancelled", "completed", "failed"})


def cancel(job_id):
    return request("DELETE", "/jobs/" + job_id, timeout=15)


def snapshot_submit(path, *, actor_account_id=None):
    value = request("POST", "/snapshots/" + path.name.split(".", 1)[0],
                    package=path, actor_account_id=actor_account_id)
    if value.get("result") is None and value.get("result_available"):
        value = job(value["id"])
    return verification_run(value)


def verification_run(value):
    result = value.get("result")
    status = value["status"]
    if status == "completed" and result:
        status = result["final_status"]
    elif status == "running":
        status = "judging"
    elif status == "failed":
        status, result = "system_error", {"final_status": "system_error"}
    if result:
        for case in result.get("testcase_results") or []:
            encoded = case.get("output_base64")
            if encoded is not None:
                content = base64.b64decode(encoded, validate=True)
                case.update(output_available=True, output_size=len(content), output_sha256=hashlib.sha256(content).hexdigest())
    return {**value, "status": status, "result": result,
            "runtime_revision": value.get("execution_revision") or get_settings().runtime_revision}
