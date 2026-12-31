"""SQL-filtered library pages; never load documents outside the current page."""
from sqlalchemy import String, and_, case, cast, func, or_, select

from .db import Access, Folder, ImportSource, Placement, Problem, SharedPlacement, SharedWorkspace, User, WorkingCopy, WorkspaceMember
from .folder_access import problem_access_context, workspace_ids
from .pagination import page_rows
from .permissions import EDIT


def in_library():
    # Management drafts reopen from the admin list, separately from personal projects.
    return ~select(ImportSource.problem_id).where(
        ImportSource.problem_id == Problem.id, ImportSource.kind == "managed"
    ).exists()


def catalog(db, user, serialize, *, page=1, page_size=20, location="all", scope="all", q="", deleted=False):
    inherited = Folder.workspace_id.in_(workspace_ids(db, user.id))
    folder = case((inherited, SharedPlacement.folder_id), else_=Placement.folder_id)
    query = (select(Problem)
        .outerjoin(Access, and_(Access.problem_id == Problem.id, Access.user_id == user.id))
        .outerjoin(Placement, and_(Placement.problem_id == Problem.id, Placement.user_id == user.id))
        .outerjoin(SharedPlacement, SharedPlacement.problem_id == Problem.id)
        .outerjoin(Folder, Folder.id == SharedPlacement.folder_id)
        .where(Problem.deleted == deleted, or_(Access.problem_id.is_not(None), inherited)))
    if not deleted:
        query = query.where(in_library())
    # This is a grouped count over IDs/placements, not a load of all projects.
    counts = db.execute(query.with_only_columns(folder, func.count()).group_by(folder)).all()
    navigation = {"total": sum(count for _, count in counts),
                  "folders": {ident or "root": count for ident, count in counts}}
    if scope == "mine":
        query = query.where(Access.role == "OWNER")
    elif scope == "shared":
        query = query.where(or_(Access.role.is_(None), Access.role != "OWNER"))
    if q:
        # A private working-copy title is searchable only while its author
        # retains an editing/translation grant. Revocation takes effect here.
        keys = sorted(EDIT | {"translate"})
        direct_edit = or_(Access.role == "OWNER",
            and_(Access.permissions.is_(None), or_(Access.role == "WRITE", Access.translator.is_(True))),
            *(Access.permissions[key].as_boolean().is_(True) for key in keys))
        shared_edit = or_(SharedWorkspace.owner_id == user.id, WorkspaceMember.role == "OWNER",
            and_(WorkspaceMember.permissions.is_(None), WorkspaceMember.role.in_(["ADMIN", "EDITOR", "TRANSLATOR"])),
            *(WorkspaceMember.permissions[key].as_boolean().is_(True) for key in keys))
        query = (query.outerjoin(WorkingCopy, and_(WorkingCopy.problem_id == Problem.id, WorkingCopy.user_id == user.id))
            .outerjoin(SharedWorkspace, SharedWorkspace.id == Folder.workspace_id)
            .outerjoin(WorkspaceMember, and_(WorkspaceMember.workspace_id == SharedWorkspace.id, WorkspaceMember.user_id == user.id))
            .join(User, User.id == Problem.owner_id))
        use_working = and_(WorkingCopy.problem_id.is_not(None), or_(direct_edit, shared_edit))
        name = case((use_working, WorkingCopy.document["info"]["name"].as_string()),
                    else_=Problem.document["info"]["name"].as_string())
        tags = case((use_working, cast(WorkingCopy.document["info"]["tags"], String)),
                    else_=cast(Problem.document["info"]["tags"], String))
        search = func.lower(func.coalesce(name, "") + " " + Problem.slug + " "
                            + func.coalesce(User.public_handle, "") + " " + func.coalesce(tags, ""))
        query = query.where(search.contains(q.lower(), autoescape=True))
    elif location != "all" and not deleted:
        query = query.where(folder.is_(None) if location == "root" else folder == location)
    rows, meta = page_rows(db, query.order_by(Problem.updated_at.desc(), Problem.id.desc()), page, page_size)
    problems = [row[0] for row in rows]
    context = problem_access_context(db, [p.id for p in problems], user.id)
    return {**meta, "items": [serialize(db, p, user, context) for p in problems], "navigation": navigation}
