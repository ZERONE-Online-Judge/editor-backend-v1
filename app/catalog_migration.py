"""Migrate current authoring state without rewriting revisions or job evidence."""
from copy import deepcopy
import hashlib
import json
from sqlalchemy import select, update
from .judge_catalog import CATALOG_ID, CATALOG_DIGEST, canonical_language, migrate_limit_keys, migrate_languages


def require_job_catalog(job):
    """Never execute or re-attest a job from a different runtime generation."""
    if ((job.options.get("catalog_id"), job.options.get("catalog_digest"))
            != (CATALOG_ID, CATALOG_DIGEST)):
        from .domain import fail
        fail("catalog_job_obsolete", "이전 채점 환경의 작업입니다. 새 작업으로 다시 요청해 주세요.", 409)


def migrated_document(document):
    doc = deepcopy(document)
    for section in ("files", "solutions"):
        for source in doc.get(section, {}).values():
            if source.get("language") != "text":
                source["language"] = canonical_language(source.get("language", "cpp17"))
            policy = source.get("resource_policy")
            if isinstance(policy, dict) and isinstance(policy.get("languages"), list):
                policy["languages"] = migrate_languages(policy["languages"])
    if "language_resource_limits" in doc:
        doc["language_resource_limits"] = migrate_limit_keys(doc["language_resource_limits"])
    doc["catalog_id"], doc["catalog_digest"] = CATALOG_ID, CATALOG_DIGEST
    return doc


def migrate_project(db, problem):
    from .db import Problem, Revision, WorkingCopy, now
    if migrated_document(problem.document) == problem.document:
        return False
    locked = db.scalar(select(Problem).where(Problem.id == problem.id).with_for_update().execution_options(populate_existing=True))
    original = deepcopy(locked.document)
    migrated = migrated_document(original)
    if migrated == original:
        return False
    revision, timestamp = locked.revision, now()
    copies = list(db.scalars(select(WorkingCopy).where(WorkingCopy.problem_id == locked.id).with_for_update()))
    changed = db.execute(update(Problem).where(Problem.id == locked.id, Problem.revision == revision)
                         .values(document=migrated, revision=revision + 1, updated_at=timestamp))
    if changed.rowcount != 1:
        db.rollback()
        from .domain import fail
        fail("workspace_changed", "문제의 채점 환경이 갱신되었습니다. 다시 열어 주세요.", 409)
    for working in copies:
        values = {"base_document": migrated_document(working.base_document),
                  "document": migrated_document(working.document), "version": working.version + 1,
                  "updated_at": timestamp}
        if working.base_revision == revision:
            values["base_revision"] = revision + 1
        result = db.execute(update(WorkingCopy).where(WorkingCopy.problem_id == working.problem_id,
                    WorkingCopy.user_id == working.user_id, WorkingCopy.version == working.version).values(**values))
        if result.rowcount != 1:
            db.rollback()
            from .domain import fail
            fail("workspace_changed", "작업 사본을 저장한 뒤 채점 환경 이관을 다시 시도해 주세요.", 409)
    db.add(Revision(problem_id=locked.id, number=revision + 1, author_id=locked.owner_id,
                    message="채점 언어 환경 자동 이관 · " + CATALOG_ID, minor=True, document=migrated))
    db.commit()
    db.refresh(problem)
    return True
