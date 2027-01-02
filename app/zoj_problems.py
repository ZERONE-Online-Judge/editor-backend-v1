"""Request public problem review from the independent ZOJ Problems service."""
import json
from typing import Annotated
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from pydantic import Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import current_user
from .config import get_settings
from .db import ImportSource, Publication, User, session_dependency
from .domain import authorize, fail
from .file_limits import MAX_ZOJ_ARCHIVE_BYTES
from .schema import Strict
from .zoj import PROBLEMS_BRIDGE_PURPOSE, contests, remote, verified_package

router = APIRouter(prefix="/api/problems", tags=["ZOJ Problems publication"])
bridge_path = "/api/editor/problems/publication-requests"
update_bridge_path = "/api/editor/problems/publication-updates"
problem_id_pattern = r"^[a-f0-9]{32}$"
Handle = Annotated[str, Field(pattern=r"^[a-z0-9_.]{3,24}$")]


class SourceSection(Strict):
    season: str = Field(default="", max_length=120)
    stage: str = Field(default="", max_length=120)
    division: str = Field(default="", max_length=120)
    division_id: UUID | None = None
    event_type: str = Field(default="", max_length=120)
    code: str = Field(default="", max_length=32)

    @field_validator("season", "stage", "division", "event_type", "code")
    @classmethod
    def printable(cls, value):
        if not value.isprintable():
            raise ValueError("출처에 줄바꿈이나 제어 문자를 사용할 수 없습니다.")
        return value.strip()


class SourcePath(Strict):
    source_id: int | None = Field(default=None, ge=1, le=2**63-1, strict=True)
    year: int | None = Field(default=None, ge=1900, le=2099, strict=True)
    entries: list[SourceSection] = Field(default_factory=list, max_length=12)

    def signed_value(self, contest):
        divisions = {str(d["id"]): d["name"] for d in contest.get("divisions", [])} if contest else {}
        entries = []
        for section in self.entries:
            entry = section.model_dump(mode="json", exclude_defaults=True)
            if section.division_id:
                name = divisions.get(str(section.division_id))
                if not name:
                    fail("unknown_division", "해당 대회의 부문을 다시 선택해 주세요.", 422)
                entry["division"] = name
            elif contest and section.division:
                fail("unknown_division", "ZOJ 대회는 등록된 부문을 선택해 주세요.", 422)
            if not entry or entry in entries:
                fail("invalid_section", "빈 출처 또는 동일한 부문과 문제 번호가 있습니다.", 422)
            entries.append(entry)
        data = self.model_dump(exclude_defaults=True, exclude={"entries"})
        if entries:
            data["entries"] = entries
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class PublicationRequest(Strict):
    job_id: str = Field(pattern=problem_id_pattern)
    contest_title: str | None = Field(default=None, max_length=200)
    contest_id: UUID | None = None
    source_url: str | None = Field(default=None, max_length=1000)
    source_path: SourcePath | None = None
    credit_author: bool | None = Field(default=None, strict=True)
    author_handles: list[Handle] = Field(default_factory=list, max_length=50)
    reviewer_handles: list[Handle] = Field(default_factory=list, max_length=50)
    target_problem_id: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    expected_revision: int | None = Field(default=None, ge=1, le=2**31 - 1, strict=True)

    @field_validator("contest_title")
    @classmethod
    def clean_contest(cls, value):
        if value is None:
            return None
        if not value.strip() or not value.isprintable():
            raise ValueError("출처에 표시할 대회명을 입력해 주세요.")
        return " ".join(value.split())

    @field_validator("target_problem_id", mode="before")
    @classmethod
    def target_id(cls, value):
        # Public Problems IDs are strings in catalog responses. Accept that
        # representation as well as integers without accepting booleans/floats.
        if isinstance(value, str) and value.isascii() and value.isdecimal() and 0 < len(value) <= 19:
            return int(value)
        return value

    @model_validator(mode="after")
    def paired_target(self):
        if (self.target_problem_id is None) != (self.expected_revision is None):
            raise ValueError("수정할 공개 문제와 확인한 버전을 함께 선택해 주세요.")
        for group in (self.author_handles, self.reviewer_handles):
            if len(group) != len(set(group)):
                raise ValueError("같은 역할에 같은 기여자를 두 번 등록할 수 없습니다.")
        if self.target_problem_id is not None and (self.contest_title or self.contest_id or self.source_path
                                                   or self.source_url is not None or self.credit_author is not None
                                                   or self.author_handles or self.reviewer_handles):
            raise ValueError("수정 요청에서는 기존 출처와 기여자가 유지됩니다.")
        if self.contest_id and (self.contest_title or self.source_url is not None):
            raise ValueError("ZOJ 대회 정보는 대회에서 가져옵니다.")
        if self.source_path:
            if self.source_path.source_id:
                if self.contest_id or self.contest_title or self.source_url is not None:
                    raise ValueError("기존 출처와 새 대회를 동시에 선택할 수 없습니다.")
            elif not self.contest_id and not self.contest_title:
                raise ValueError("출처에 해당하는 대회를 선택해 주세요.")
        if self.source_url is not None:
            url = urlsplit(self.source_url)
            if (not self.contest_title or url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                    or not self.source_url.isprintable() or any(c.isspace() for c in self.source_url)):
                raise ValueError("외부 대회명과 원문 주소를 확인해 주세요.")
        return self


@router.get("/{problem_id}/zoj-problems-publications")
def publications(problem_id: str = Path(pattern=problem_id_pattern), user: User = Depends(current_user),
                 db: Session = Depends(session_dependency)):
    authorize(db, problem_id, user, permission="publish")
    settings = get_settings()
    if not settings.problems_api_url:
        return {"configured": False, "requests": []}
    origin = db.get(ImportSource, problem_id)
    if origin and origin.kind in ("review", "revision"):
        return {"configured": True, "review_only": True, "requests": [], "targets": []}
    pinned = origin and origin.kind in ("published", "managed")
    query = urlencode({"source_problem_id": problem_id})
    result = remote("GET", f"{bridge_path}?{query}", user, timeout=15, purpose=PROBLEMS_BRIDGE_PURPOSE)
    if pinned:
        query += "&" + urlencode({"target_problem_id": origin.reference})
    updates = remote("GET", f"{update_bridge_path}?{query}", user, timeout=15, purpose=PROBLEMS_BRIDGE_PURPOSE)
    if any(not isinstance(value, list) for value in (result.get("requests"), updates.get("requests"), updates.get("targets"))):
        fail("problems_invalid_response", "ZOJ Problems 요청 목록 응답을 확인할 수 없습니다.", 503)
    details = {}
    if pinned:
        details["base_revision"] = origin.revision
    else:
        if result.get("author_handle"):
            details["author_handle"] = result["author_handle"]
        transfers = db.scalars(select(Publication).where(
            Publication.problem_id == problem_id, Publication.result["problem_id"].as_string().is_not(None),
        ).order_by(Publication.created_at.desc(), Publication.operation_id.desc()).limit(100)).all()
        if transfers:
            details["contest_links"] = [{"contest_id": t.contest_id, "id": t.result["problem_id"],
                                         "division_id": t.division_id, "code": t.problem_code} for t in transfers]
        if origin and origin.kind == "contest":
            details["last_contest_id"] = origin.reference.split("/")[0]
        elif transfers:
            details["last_contest_id"] = transfers[0].contest_id
    return {"configured": True, **details, "public_origin": settings.problems_public_origin.rstrip("/"),
            "requests": [*result["requests"], *updates["requests"]], "targets": updates["targets"]}


@router.get("/{problem_id}/zoj-problems-sources")
def find_sources(problem_id: str = Path(pattern=problem_id_pattern),
                 q: str = Query(min_length=1, max_length=200),
                 user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    authorize(db, problem_id, user, permission="publish")
    query = urlencode({"source_problem_id": problem_id, "source_query": q})
    result = remote("GET", f"{bridge_path}?{query}", user, timeout=10, purpose=PROBLEMS_BRIDGE_PURPOSE)
    return {"sources": result.get("sources", [])}


@router.get("/{problem_id}/zoj-problems-contributors")
def find_contributors(problem_id: str = Path(pattern=problem_id_pattern),
                      prefix: str = Query(pattern=r"^[a-z0-9_.]{2,24}$"),
                      user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    authorize(db, problem_id, user, permission="publish")
    query = urlencode({"source_problem_id": problem_id, "contributor_prefix": prefix})
    result = remote("GET", f"{bridge_path}?{query}", user, timeout=10, purpose=PROBLEMS_BRIDGE_PURPOSE)
    return {"handles": result.get("handles", [])}


@router.post("/{problem_id}/zoj-problems-publications")
def request_publication(values: PublicationRequest, problem_id: str = Path(pattern=problem_id_pattern),
                        user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    if not get_settings().problems_api_url:
        fail("problems_not_configured", "ZOJ Problems 전송 연결이 아직 설정되지 않았습니다.", 503)
    job, path, sha = verified_package(problem_id, values.job_id, user, db)
    origin = db.get(ImportSource, problem_id)
    pinned = origin is not None and origin.kind in ("published", "managed")
    if values.target_problem_id is not None and not pinned:
        fail("published_source_required", "문제집에서 최신 승인본을 에디터로 열어 수정해 주세요.", 409)
    if pinned and (
        str(values.target_problem_id) != origin.reference or values.expected_revision != origin.revision
    ):
        fail("wrong_publication_base", "가져온 문제 번호와 버전으로만 수정 요청을 보낼 수 있습니다.", 409)
    if path.stat().st_size > MAX_ZOJ_ARCHIVE_BYTES:
        fail("problems_package_too_large", "ZOJ Problems 공개 요청은 2GiB 이하의 검증 패키지만 지원합니다.", 413)
    params = {"source_problem_id": problem_id, "source_revision": job.revision}
    contest = None
    target = bridge_path
    if pinned:
        target = update_bridge_path
        # Sign the server-recorded import origin, never a target supplied by the browser.
        params.update(target_problem_id=origin.reference, expected_revision=origin.revision, base_kind=origin.kind)
    elif values.contest_id or (origin and origin.kind == "contest"):
        contest_id = str(values.contest_id) if values.contest_id else origin.reference.split("/")[0]
        if origin and origin.kind == "contest" and (origin.reference.split("/")[0] != contest_id or values.contest_title):
            fail("wrong_contest", "가져온 대회가 출처로 유지됩니다.", 409)
        contest = next((item for item in contests(user)["contests"] if item["id"] == contest_id), None)
        if not contest:
            fail("contest_unavailable", "대회 정보와 권한을 확인해 주세요.", 403)
        params.update(contest_id=contest_id, contest_title=contest["title"])
    elif values.contest_title:
        params["contest_title"] = values.contest_title
        if values.source_url:
            params["source_url"] = values.source_url
    existing = values.source_path and values.source_path.source_id
    if values.source_path:
        if existing and contest:
            fail("wrong_contest", "가져온 대회가 출처로 유지됩니다.", 409)
        params["source_path"] = values.source_path.signed_value(contest)
    if values.credit_author is not None:
        if not values.credit_author and not values.author_handles and "contest_title" not in params and not existing:
            fail("source_required", "직접 제작한 문제가 아니면 대회 출처를 선택해 주세요.", 422)
        params["credit_author"] = "true" if values.credit_author else "false"
    if values.author_handles:
        params["author_handles"] = ",".join(values.author_handles)
    if values.reviewer_handles:
        params["reviewer_handles"] = ",".join(values.reviewer_handles)
    query = f"{target}?{urlencode(params)}"
    if len(query) > 7800:
        fail("source_too_long", "출처 또는 기여자 정보가 너무 깁니다. 입력 내용을 줄여 주세요.", 422)
    return remote("POST", query, user, path, sha, purpose=PROBLEMS_BRIDGE_PURPOSE)
