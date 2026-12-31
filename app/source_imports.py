"""Fetch a private source package through the authenticated service bridges."""
import hashlib
import json
import re
import tempfile
from .admission import import_budget
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .auth import current_user
from .config import get_settings
from .db import ImportSource, Problem, User, session_dependency
from .domain import fail
from .packages import ImportInfo, archive_limit_message, checked_archive, restore_package
from .schema import Strict
from .zoj import PROBLEMS_BRIDGE_PURPOSE, ZOJ_BRIDGE_PURPOSE, bridge_request

router = APIRouter(prefix="/api/imports", tags=["packages"])


class Workbook(Strict):
    kind: Literal["problems"]
    token: str = Field(pattern=r"^[a-f0-9]{64}$")


class Contest(Strict):
    kind: Literal["contest"]
    contest_id: UUID
    problem_id: UUID


def download(source, user, target, limit):
    if isinstance(source, Contest):
        method, body, purpose = "GET", b"", ZOJ_BRIDGE_PURPOSE
        path = f"/api/editor/contests/{source.contest_id}/problems/{source.problem_id}/archive"
    else:
        method, body, purpose = "POST", source.token.encode(), PROBLEMS_BRIDGE_PURPOSE
        path = "/api/editor/problems/export"
    url, headers, context = bridge_request(method, path, user, hashlib.sha256(body).hexdigest(), purpose)
    try:
        with httpx.Client(timeout=httpx.Timeout(300, connect=5), verify=context,
                          follow_redirects=False, trust_env=False) as client:
            with client.stream(method, url, headers=headers, content=body) as response:
                if response.status_code in (401, 403):
                    fail("import_denied", "같은 계정의 문제 자료 권한을 확인하고 원래 화면에서 다시 열어 주세요.", 403)
                if response.status_code == 409:
                    fail("import_changed", "원본이 바뀌었습니다. 최신 버전에서 다시 열어 주세요.", 409)
                if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0] != "application/zip":
                    fail("import_unavailable", "문제 자료를 가져오지 못했습니다. 원래 화면에서 다시 열어 주세요.", 502)
                if isinstance(source, Contest):
                    origin = ImportSource(kind="contest", reference=f"{source.contest_id}/{source.problem_id}", revision=0)
                else:
                    kind = response.headers["x-zoj-source"]
                    ref = response.headers["x-zoj-reference"]
                    revision = int(response.headers["x-zoj-revision"])
                    pattern = r"[a-f0-9]{32}" if kind == "revision" else r"[1-9][0-9]{0,18}"
                    if kind not in ("review", "revision", "published") or not re.fullmatch(pattern, ref) or not 0 <= revision <= 2**31-1:
                        raise ValueError("invalid source")
                    # Only the signed Problems bridge can mark a management import.
                    if kind == "published" and response.headers.get("x-zoj-workspace") == "managed":
                        kind = "managed"
                    origin = ImportSource(kind=kind, reference=ref, revision=revision)
                for block in response.iter_bytes(1024**2):
                    if target.tell() + len(block) > limit:
                        fail("too_large", archive_limit_message(limit), 413)
                    target.write(block)
                return origin
    except (httpx.HTTPError, ValueError, KeyError):
        fail("import_failed", "자료를 가져오지 못했습니다. 원래 화면에서 다시 열어 주세요.", 502)


def open_source(db, user, target, origin):
    with checked_archive(target) as archive:
        if "manifest.json" not in archive.namelist() or archive.getinfo("manifest.json").file_size > 8 * 1024**2:
            fail("invalid_source", "ZOJ 문제 정보를 찾지 못했습니다.")
        manifest = archive.read("manifest.json")
        try:
            title = json.loads(manifest)["problem"]["title"]
            values = ImportInfo(name=title, slug="zoj-" + uuid4().hex)
        except (ValueError, TypeError, KeyError):
            fail("invalid_source", "에디터에서 열 수 없는 문제 정보입니다.")
    # Deduplicate only after reauthorizing and receiving the current version.
    # A review always opens the submitted candidate, never an edited draft.
    if origin.kind in ("contest", "published", "managed"):
        identity = f"{user.id}/{origin.kind}/{origin.reference}/{origin.revision}".encode()
        if origin.kind == "contest":
            identity += manifest
        origin.key = hashlib.sha256(identity).hexdigest()
        existing = db.scalar(select(ImportSource).where(ImportSource.key == origin.key))
        if existing:
            project = db.get(Problem, existing.problem_id)
            if project.owner_id == user.id and not project.deleted:
                return {"id": project.id, "reused": True}
            existing.key = None
            db.flush()
    try:
        return restore_package(target, values, None, user, db, origin=origin)
    except IntegrityError:
        db.rollback()
        if origin.kind == "managed":
            fail("import_in_progress", "같은 문제를 열고 있습니다. 관리자 목록에서 다시 열어 주세요.", 409)
        fail("import_in_progress", "같은 자료를 이미 가져왔습니다. 내 문제에서 확인하세요.", 409)


@router.post("/source")
def import_source(source: Annotated[Workbook | Contest, Field(discriminator="kind")],
                  user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    settings = get_settings()
    db.close()
    with import_budget.reserve(settings):
        directory = settings.data_dir / "imports"
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=directory) as target:
            origin = download(source, user, target, settings.max_archive_bytes)
            result = open_source(db, user, target, origin)
            return {**result, "source": origin.kind, "reference": origin.reference, "revision": origin.revision}
