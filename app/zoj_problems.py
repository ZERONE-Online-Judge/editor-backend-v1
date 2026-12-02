"""Request public problem review from the independent ZOJ Problems service."""
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Path
from pydantic import Field
from sqlalchemy.orm import Session

from .auth import current_user
from .config import get_settings
from .db import User, session_dependency
from .domain import authorize, fail
from .schema import Strict
from .zoj import PROBLEMS_BRIDGE_PURPOSE, remote, verified_package

router = APIRouter(prefix="/api/problems", tags=["ZOJ Problems publication"])
bridge_path = "/api/editor/problems/publication-requests"
problem_id_pattern = r"^[a-f0-9]{32}$"
MAX_PROBLEMS_PACKAGE_BYTES = 512 * 1024**2


class PublicationRequest(Strict):
    job_id: str = Field(pattern=problem_id_pattern)


@router.get("/{problem_id}/zoj-problems-publications")
def publications(problem_id: str = Path(pattern=problem_id_pattern), user: User = Depends(current_user),
                 db: Session = Depends(session_dependency)):
    authorize(db, problem_id, user, permission="publish")
    settings = get_settings()
    if not settings.problems_api_url:
        return {"configured": False, "requests": []}
    query = urlencode({"source_problem_id": problem_id})
    result = remote("GET", f"{bridge_path}?{query}", user, timeout=15, purpose=PROBLEMS_BRIDGE_PURPOSE)
    return {"configured": True, "public_origin": settings.problems_public_origin.rstrip("/"), "requests": result["requests"]}


@router.post("/{problem_id}/zoj-problems-publications")
def request_publication(values: PublicationRequest, problem_id: str = Path(pattern=problem_id_pattern),
                        user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    if not get_settings().problems_api_url:
        fail("problems_not_configured", "ZOJ Problems 전송 연결이 아직 설정되지 않았습니다.", 503)
    job, path, sha = verified_package(problem_id, values.job_id, user, db)
    if path.stat().st_size > MAX_PROBLEMS_PACKAGE_BYTES:
        fail("problems_package_too_large", "ZOJ Problems 공개 요청은 512MiB 이하의 검증 패키지만 지원합니다.", 413)
    query = urlencode({"source_problem_id": problem_id, "source_revision": job.revision})
    return remote("POST", f"{bridge_path}?{query}", user, path, sha, purpose=PROBLEMS_BRIDGE_PURPOSE)
