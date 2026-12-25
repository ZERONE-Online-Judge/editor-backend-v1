"""Purge exactly the owner's confirmed trash snapshot, never a live workspace."""
from hashlib import sha256
from typing import Annotated

from fastapi import Depends
from pydantic import Field
from sqlalchemy import delete, insert, literal, select
from sqlalchemy.orm import Session

from .auth import current_user
from .db import (Blob, Collection, FolderPackageExport, Issue, Job, PreparedWarm, Problem,
                 Publication, TrashFile, User, now, session_dependency)
from .domain import fail
from .folders import lock_user
from .schema import Strict


class TrashSelection(Strict):
    # Explicit null is the entire owner's trash across pages. Omission is an error.
    ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]] | None = Field(min_length=1, max_length=100)


class TrashConfirmation(TrashSelection):
    snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")


def plan(db, owner, selection, *, lock=False):
    query = select(Problem.id, Problem.updated_at, Problem.revision).where(
        Problem.deleted.is_(True), Problem.owner_id == owner.id).order_by(Problem.id)
    if selection.ids is not None:
        query = query.where(Problem.id.in_(selection.ids))
    if lock:
        lock_user(db, owner)
        query = query.with_for_update()
    rows = db.execute(query).all()
    ids = {row.id for row in rows}
    if selection.ids is not None and len(ids) != len(selection.ids):
        fail("trash_changed", "내 휴지통에 없는 문제가 있습니다. 목록을 새로고침해 주세요.", 409)
    protected = set(db.scalars(select(Publication.problem_id).where(Publication.problem_id.in_(ids))))
    busy = set(db.scalars(select(Job.problem_id).where(
        Job.problem_id.in_(ids), Job.status.in_(["queued", "running"]))))
    warm = select(PreparedWarm.problem_id, PreparedWarm.state).where(PreparedWarm.problem_id.in_(ids))
    busy.update(pid for pid, state in db.execute(warm.with_for_update() if lock else warm) if state == "building")
    for items in db.scalars(select(FolderPackageExport.items).where(FolderPackageExport.status.in_(["queued", "running"]))):
        busy.update(item["problem_id"] for item in items if item.get("problem_id") in ids)
    busy -= protected
    targets = ids - busy - protected
    signature = sha256(f"{owner.id}:{selection.ids is None}".encode())
    for row in rows:
        signature.update(f"{row.id}/{row.updated_at}/{row.revision}/{row.id in targets};".encode())
    return targets, {"snapshot": signature.hexdigest(), "count": len(targets),
                     "published": len(protected), "busy": len(busy)}


def preview(selection: TrashSelection, user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    return plan(db, user, selection)[1]


def purge(selection: TrashConfirmation, user: User = Depends(current_user), db: Session = Depends(session_dependency)):
    ids, summary = plan(db, user, selection, lock=True)
    if summary["snapshot"] != selection.snapshot or not ids:
        fail("trash_changed", "삭제 대상이 변경되었습니다. 목록을 새로고침하고 다시 확인해 주세요.", 409)
    # Queue in the same transaction. Workers only see committed removals, after
    # a grace period for downloads, rollouts and cancelled jobs winding down.
    due = literal(now() + 600)
    for query in (
        select(literal("blob"), Blob.sha256, due).where(Blob.problem_id.in_(ids)).distinct(),
        select(Job.kind, Job.id, due).where(Job.problem_id.in_(ids), Job.kind.in_(["package", "render"])),
        select(literal("marker"), Problem.id, due).where(Problem.id.in_(ids)),
    ):
        db.execute(insert(TrashFile).from_select(["kind", "key", "available_at"], query))
    affected = [key for key, members in db.execute(select(Collection.id, Collection.problem_ids))
                if ids.intersection(members)]
    if affected:
        for collection in db.scalars(select(Collection).where(Collection.id.in_(affected))
                                     .order_by(Collection.id).with_for_update()):
            collection.problem_ids = [pid for pid in collection.problem_ids if pid not in ids]
    db.execute(delete(Issue).where(Issue.problem_id.in_(ids)))
    db.execute(delete(Job).where(Job.problem_id.in_(ids)))
    db.execute(delete(Problem).where(Problem.id.in_(ids)))
    db.commit()
    return {"deleted": len(ids)}
