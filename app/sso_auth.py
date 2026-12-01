"""Use the independent SSO as the Editor's account and session authority."""

import asyncio
import json
import re
import ssl
from functools import lru_cache

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, EmailStr, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .config import get_settings
from .domain import fail
from .shared_auth import domain, linked_user, sync_sso_handle, sync_user

COOKIE = "zoj_identity"
MAX_RESPONSE_BYTES = 65536
# The directory must continue recognizing IDs registered before the new format.
HANDLE_PATTERN = r"^(?:[a-z0-9_.]{4,16}|[a-z0-9][a-z0-9_]{2,23})$"


class Identity(BaseModel):
    account_id: str = Field(min_length=1, max_length=36)
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=120)
    handle: str | None = Field(pattern=HANDLE_PATTERN)
    handle_changed_at: int | None = Field(default=None, ge=0)
    is_service_master: bool = False


class SessionIdentity(Identity):
    session_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    expires_at: int


def clear_cookie(response):
    response.delete_cookie(COOKIE, path="/", domain=domain(), httponly=True,
                           secure=get_settings().env == "production", samesite="lax")


@lru_cache
def client():
    ca_file = get_settings().sso_ca_file
    verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
    return httpx.Client(timeout=httpx.Timeout(10, connect=4), follow_redirects=False,
                        trust_env=False, verify=verify)


def call(action: str, values: dict) -> dict:
    settings = get_settings()
    key = settings.sso_client_secret
    if settings.auth_mode != "sso" or not key or not settings.sso_api_url:
        fail("shared_auth_configuration", "ZOJ SSO 연결 설정을 확인해 주세요.", 503)
    url = settings.sso_api_url.rstrip("/") + "/services/editor/" + action
    try:
        with client().stream("POST", url, json=values,
                             headers={"Authorization": f"Bearer {key.get_secret_value()}"}) as response:
            payload = bytearray()
            for chunk in response.iter_bytes():
                payload.extend(chunk)
                if len(payload) > MAX_RESPONSE_BYTES:
                    fail("shared_auth_invalid", "ZOJ SSO 서버 응답이 올바르지 않습니다.", 502)
            code = response.status_code
    except (OSError, httpx.HTTPError):
        fail("shared_auth_unavailable", "ZOJ SSO에 연결하지 못했습니다. 잠시 후 다시 시도하세요.", 503)

    try:
        result = json.loads(payload)
        if not isinstance(result, dict):
            raise ValueError()
    except ValueError:
        fail("shared_auth_invalid", "ZOJ SSO 서버 응답이 올바르지 않습니다.", 502)

    if not 200 <= code < 300:
        error = result.get("error") or result.get("detail")
        if not isinstance(error, dict):
            error = {}
        name = error.get("code")
        if code == 403:
            # An invalid service key is an outage, not a browser logout.
            fail("shared_auth_configuration", "ZOJ SSO 연결 설정을 확인해 주세요.", 503)
        if code == 401 and name == "authentication_required":
            fail("authentication_required", "로그인이 필요합니다.", 401)
        if code == 401 and name == "account_suspended":
            details = error.get("details")
            reason = details.get("reason") if isinstance(details, dict) else None
            fail("account_suspended", "계정이 정지되었습니다.", 401,
                 details={"reason": reason} if isinstance(reason, str) else {})
        if code == 401:
            fail("shared_auth_configuration", "ZOJ SSO 연결 설정을 확인해 주세요.", 503)
        if code in {404, 409, 422, 429}:
            fail(name or "shared_auth_failed", error.get("message") or "ZOJ SSO 요청을 처리할 수 없습니다.", code)
        fail("shared_auth_unavailable", "ZOJ SSO에 연결하지 못했습니다. 잠시 후 다시 시도하세요.", 503)

    data = result.get("data")
    if not isinstance(data, dict):
        fail("shared_auth_invalid", "ZOJ SSO 서버 응답이 올바르지 않습니다.", 502)
    return data


def identity(data, *, with_session=False):
    model = SessionIdentity if with_session else Identity
    try:
        return model.model_validate(data).model_dump()
    except ValidationError:
        fail("shared_auth_invalid", "ZOJ SSO 계정 응답이 올바르지 않습니다.", 502)


def session_token(request):
    return request.cookies.get(COOKIE, "")


def session(request):
    token = session_token(request)
    if not token:
        fail("authentication_required", "로그인이 필요합니다.", 401)
    return identity(call("session", {"session_token": token}), with_session=True)


def current_user(request, db):
    return sync_user(db, session(request), sso_profile=True)


def find_account(identifier):
    identifier = identifier.strip().removeprefix("@").lower()
    field = "email" if "@" in identifier else "handle"
    if field == "handle" and not re.fullmatch(HANDLE_PATTERN, identifier):
        return None
    try:
        return identity(call(f"accounts/by-{field}", {field: identifier}))
    except HTTPException as error:
        if error.status_code == 404:
            return None
        raise


def local_member(db, target):
    if not target:
        return None
    member = linked_user(db, target)
    if member and member.central_account_id == target["account_id"]:
        # Share the authorized caller's transaction. A failed grant must not
        # make changes to another member or create a second local identity.
        sync_sso_handle(db, member, target)
    return member


async def session_events(request, session_id):
    # SSO introspection gives the same revocation result on requests and on the
    # editor's existing SSE connection. Bound the lifetime for graceful drains.
    for _ in range(8):
        if await request.is_disconnected():
            return
        await asyncio.sleep(15)
        if await request.is_disconnected():
            return
        try:
            await run_in_threadpool(call, f"sessions/{session_id}/introspect", {})
        except HTTPException as error:
            if error.status_code == 401:
                data = {}
                details = error.detail if isinstance(error.detail, dict) else {}
                if details.get("code") == "account_suspended":
                    suspension = details.get("details")
                    reason = suspension.get("reason") if isinstance(suspension, dict) else None
                    data = {"code": "account_suspended", **({"reason": reason} if isinstance(reason, str) else {})}
                yield f"event: session_revoked\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            return
        yield ": connected\n\n"
