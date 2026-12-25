import uuid
from datetime import datetime, timezone
from sqlalchemy import Index, JSON, BigInteger, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, event, func
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from .config import get_settings


UNREGISTERED_ACCOUNT_LABEL = "아이디 미등록"


def now() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def uid() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    pass


class PreparedWarm(Base):
    __tablename__ = 'prepared_checker_warm'
    problem_id: Mapped[str] = mapped_column(ForeignKey('problems.id',ondelete='CASCADE'),primary_key=True)
    document: Mapped[dict] = mapped_column(JSON)
    fingerprint: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20),default='pending')
    updated_at: Mapped[int] = mapped_column(Integer,default=now)
    attempts: Mapped[int] = mapped_column(Integer,default=0)
    result: Mapped[dict] = mapped_column(JSON,default=dict)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    handle: Mapped[str] = mapped_column(String(40), unique=True)
    display_name: Mapped[str] = mapped_column(String(80))
    central_account_id: Mapped[str | None] = mapped_column(String(36),nullable=True,unique=True,index=True)
    sso_handle: Mapped[str | None] = mapped_column(String(40), nullable=True)
    sso_handle_changed_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sso_display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[int] = mapped_column(default=now)

    @hybrid_property
    def public_handle(self):
        if get_settings().auth_mode == "sso":
            return self.sso_handle or ""
        return self.handle

    @public_handle.expression
    def public_handle(cls):
        if get_settings().auth_mode == "sso":
            return func.coalesce(cls.sso_handle, "")
        return cls.handle

    @hybrid_property
    def public_display_name(self):
        if get_settings().auth_mode == "sso" and self.sso_display_name is not None:
            return self.sso_display_name
        return self.display_name

    @public_display_name.expression
    def public_display_name(cls):
        if get_settings().auth_mode == "sso":
            return func.coalesce(cls.sso_display_name, cls.display_name)
        return cls.display_name

    @hybrid_property
    def public_account_label(self):
        if get_settings().auth_mode == "sso":
            return self.sso_handle or UNREGISTERED_ACCOUNT_LABEL
        return self.display_name

    @public_account_label.expression
    def public_account_label(cls):
        if get_settings().auth_mode == "sso":
            return func.coalesce(func.nullif(cls.sso_handle, ""), UNREGISTERED_ACCOUNT_LABEL)
        return cls.display_name


class LoginCode(Base):
    __tablename__ = "login_codes"
    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    requested_at: Mapped[int]
    expires_at: Mapped[int]
    attempts: Mapped[int] = mapped_column(default=0)
    window_started: Mapped[int]
    request_count: Mapped[int] = mapped_column(default=1)


class RateLimit(Base):
    __tablename__ = "rate_limits"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    started_at: Mapped[int]
    count: Mapped[int] = mapped_column(default=1)


class LoginSession(Base):
    __tablename__ = "login_sessions"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    expires_at: Mapped[int] = mapped_column(index=True)


class Problem(Base):
    __tablename__ = "problems"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    slug: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(default=0)
    document: Mapped[dict] = mapped_column(JSON)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[str] = mapped_column(String(50), default="")
    created_at: Mapped[int] = mapped_column(default=now)
    updated_at: Mapped[int] = mapped_column(default=now)
    __table_args__ = (UniqueConstraint("owner_id", "slug"),)


class ImportSource(Base):
    __tablename__ = "import_sources"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str | None] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    reference: Mapped[str] = mapped_column(String(80))
    revision: Mapped[int] = mapped_column(Integer)


class Access(Base):
    __tablename__ = "accesses"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(20), default="READ")
    permissions: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    reviewer: Mapped[bool] = mapped_column(default=False)
    translator: Mapped[bool] = mapped_column(default=False)


class AccessMail(Base):
    """Transactional outbox; access changes never depend on SMTP availability."""
    __tablename__ = "access_mail_outbox"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    kind: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(32))
    resource_name: Mapped[str] = mapped_column(String(200))
    recipient_email: Mapped[str] = mapped_column(String(254))
    actor_name: Mapped[str] = mapped_column(String(80))
    permissions: Mapped[list] = mapped_column(JSON)
    invitation_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    expires_at: Mapped[int | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[int] = mapped_column(default=now, index=True)
    lease: Mapped[str | None] = mapped_column(String(32), nullable=True)
    delivery_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[int] = mapped_column(default=now)


class SharedWorkspace(Base):
    __tablename__ = "shared_workspaces"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[int] = mapped_column(default=now)


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    workspace_id: Mapped[str] = mapped_column(ForeignKey("shared_workspaces.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[str] = mapped_column(String(20))
    permissions: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    created_at: Mapped[int] = mapped_column(default=now)


class WorkspaceInvitation(Base):
    __tablename__ = "workspace_invitations"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("shared_workspaces.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    role: Mapped[str] = mapped_column(String(20))
    permissions: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    inviter_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[int] = mapped_column(default=now)
    expires_at: Mapped[int]
    __table_args__ = (UniqueConstraint("workspace_id", "email"),)


class Folder(Base):
    __tablename__ = "folders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("folders.id", ondelete="SET NULL"), nullable=True)
    workspace_id: Mapped[str | None] = mapped_column(ForeignKey("shared_workspaces.id"), nullable=True, index=True)
    parent_key: Mapped[str] = mapped_column(String(32), default="")
    name: Mapped[str] = mapped_column(String(80))
    name_key: Mapped[str] = mapped_column(String(240))
    __table_args__ = (UniqueConstraint("user_id", "parent_key", "name_key"),)


class Placement(Base):
    __tablename__ = "problem_placements"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    folder_id: Mapped[str | None] = mapped_column(ForeignKey("folders.id", ondelete="SET NULL"), nullable=True, index=True)


class SharedPlacement(Base):
    __tablename__ = "shared_placements"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    folder_id: Mapped[str] = mapped_column(ForeignKey("folders.id", ondelete="RESTRICT"), index=True)


class WorkingCopy(Base):
    __tablename__ = "working_copies"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    base_revision: Mapped[int]
    base_document: Mapped[dict] = mapped_column(JSON)
    document: Mapped[dict] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[int] = mapped_column(default=now)


class Revision(Base):
    __tablename__ = "revisions"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    message: Mapped[str] = mapped_column(Text)
    minor: Mapped[bool] = mapped_column(default=False)
    document: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[int] = mapped_column(default=now)


class TrashFile(Base):
    __tablename__ = "trash_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    key: Mapped[str] = mapped_column(String(64))
    available_at: Mapped[int] = mapped_column(index=True)


class Blob(Base):
    __tablename__ = "blobs"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size: Mapped[int]


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    document: Mapped[dict] = mapped_column(JSON)
    document_hash: Mapped[str] = mapped_column(String(64))
    workspace_version: Mapped[int]
    revision: Mapped[int]
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    lease: Mapped[str | None] = mapped_column(String(32), nullable=True)
    heartbeat_at: Mapped[int] = mapped_column(default=now)
    created_at: Mapped[int] = mapped_column(default=now)
    started_at: Mapped[int | None] = mapped_column(nullable=True)
    finished_at: Mapped[int | None] = mapped_column(nullable=True)


class JobNotice(Base):
    __tablename__ = "job_notices"
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    recipient: Mapped[str] = mapped_column(String(36))
    created_at: Mapped[int] = mapped_column(default=now, index=True)
    outcome: Mapped[str] = mapped_column(String(20))
    is_read: Mapped[bool] = mapped_column(default=False)
    dismissed: Mapped[bool] = mapped_column(default=False)
    deleted: Mapped[bool] = mapped_column(default=False)
    __table_args__ = (Index("ix_job_notices_recipient_created", "recipient", "created_at"),)


class FolderPackageExport(Base):
    __tablename__ = "folder_package_exports"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # Keep the request and its snapshot after a folder is deleted; access is
    # checked against the live folder before scheduling or downloading.
    folder_id: Mapped[str] = mapped_column(String(32), index=True)
    folder_name: Mapped[str] = mapped_column(String(80))
    include_descendants: Mapped[bool] = mapped_column(Boolean, default=True)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    options: Mapped[dict] = mapped_column(JSON)
    items: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    created_at: Mapped[int] = mapped_column(default=now)
    last_coordinated_at: Mapped[int] = mapped_column(default=0)
    finished_at: Mapped[int | None] = mapped_column(nullable=True)


class JobApplication(Base):
    __tablename__ = "job_applications"
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    applied_at: Mapped[int] = mapped_column(default=now)
    workspace_version: Mapped[int]
    document_hash: Mapped[str] = mapped_column(String(64))


class JobDiscard(Base):
    __tablename__ = "job_discards"
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    discarded_at: Mapped[int] = mapped_column(default=now)


class PreparationEntry(Base):
    __tablename__ = "preparation_entries"
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    stage: Mapped[str] = mapped_column(String(20))
    result: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[int]
    expires_at: Mapped[int] = mapped_column(index=True)


class JobComment(Base):
    __tablename__ = "job_comments"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(default=now)


class Issue(Base):
    __tablename__ = "issues"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id"), index=True)
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20), default="BUG")
    status: Mapped[str] = mapped_column(String(20), default="OPENED")
    assignee_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    comments: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[int] = mapped_column(default=now)
    updated_at: Mapped[int] = mapped_column(default=now)


class Collection(Base):
    __tablename__ = "collections"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=uid)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    title: Mapped[str] = mapped_column(String(200))
    problem_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[int] = mapped_column(default=now)


class Publication(Base):
    __tablename__ = "zoj_publications"
    operation_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    problem_id: Mapped[str] = mapped_column(ForeignKey("problems.id"), index=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"))
    contest_id: Mapped[str] = mapped_column(String(36))
    division_id: Mapped[str] = mapped_column(String(36))
    problem_code: Mapped[str] = mapped_column(String(16))
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(default=now)


class LibraryNonce(Base):
    __tablename__ = "zoj_library_nonces"
    nonce: Mapped[str] = mapped_column(String(32), primary_key=True)
    expires_at: Mapped[int] = mapped_column(index=True)


settings = get_settings()
settings.data_dir.mkdir(parents=True, exist_ok=True)
engine = create_engine(settings.database_url, connect_args={"check_same_thread": False, "timeout": 15} if settings.database_url.startswith("sqlite") else {}, pool_pre_ping=True)
if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def sqlite_connect(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def session_dependency():
    with SessionLocal() as db:
        yield db
