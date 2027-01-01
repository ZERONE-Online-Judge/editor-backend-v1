from .file_limits import MAX_FILE_BYTES
from .judge_catalog import CATALOG_DIGEST
from pathlib import Path
from functools import lru_cache
from ipaddress import ip_address, ip_network
from pydantic import Field, SecretStr, field_validator, model_validator
from urllib.parse import urlsplit
from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict


MAX_PREPARATION_SLOTS = 64


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EDITOR_", env_file=".env", extra="ignore")
    env: str = "development"
    database_url: str = "sqlite:///./data/editor.db"
    data_dir: Path = Path("data")
    active_file_limit_bytes: int = Field(default=200 * 1024**3, ge=1)
    archive_idle_days: int = Field(default=30, ge=2, le=3650)
    work_dir: Path = Path("data/work")
    public_origin: str = "http://localhost:5190"
    core_admin_token: SecretStr | None = None
    session_secret: str = "local-only-editor-development-secret-change-in-production"
    session_days: int = 7
    mail_mode: str = "console"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = "ZOJ Editor <noreply@editor.zoj.kr>"
    runner_image: str = "zoj-editor-runtime:catalog-" + CATALOG_DIGEST[:24]
    render_image: str = "zoj-editor-renderer:catalog-" + CATALOG_DIGEST[:24]
    taskfs_helper_image: str = "zoj-editor-taskfs:v1"
    execution_transport: Literal["local", "agent"] | None = None
    judge_cache_enabled: bool = False
    judge_cache_ssd_bytes: int = Field(default=8 * 1024**3, ge=1024)
    judge_cache_hdd_bytes: int = Field(default=32 * 1024**3, ge=0)
    preparation_enabled: bool = False
    preparation_slots: int = Field(default=4, ge=1, le=MAX_PREPARATION_SLOTS)
    preparation_build_slots: int = Field(default=1, ge=1, le=8)
    preparation_memory_mib: int = Field(default=8192, ge=8192, le=65536)
    worker_concurrency: int = Field(default=8, ge=1, le=64)
    test_parallelism: int = Field(default=4, ge=1, le=16)
    execution_concurrency: int = Field(default=4, ge=1, le=16)
    preparation_per_job: int = Field(default=16, ge=1, le=MAX_PREPARATION_SLOTS)
    job_timeout_seconds: int = Field(default=1800, ge=1, le=86400)
    stress_max_seconds: int = Field(default=1800, ge=1, le=86400)
    runtime_revision: str = "editor-runtime-0.2.0-icpc"
    # Retain old environment compatibility; new online judging is always ZOJ.
    judge_backend: Literal["editor", "zoj"] = "editor"
    judge_concurrency: int = 3
    judge_request_retry_seconds: float = Field(default=120, ge=1, le=600)
    max_project_bytes: int = 8 * 1024 * 1024 * 1024
    max_uncompressed_archive_bytes: int = 16 * 1024 * 1024 * 1024
    max_upload_bytes: int = Field(default=MAX_FILE_BYTES, ge=1, le=MAX_FILE_BYTES)
    max_archive_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=1)
    folder_export_max_archive_bytes: int = Field(default=8 * 1024 ** 3, ge=1)
    core_judge_api_url: str = ""
    core_judge_token: SecretStr | None = None
    core_judge_ca_file: Path | None = None
    zoj_api_url: str = ""
    zoj_public_origin: str = "https://zoj.kr"
    zoj_bridge_secret: SecretStr | None = None
    zoj_ca_file: Path | None = None
    problems_api_url: str = ""
    problems_public_origin: str = "https://problems.zoj.kr"
    problems_bridge_secret: SecretStr | None = None
    problems_ca_file: Path | None = None
    problems_allow_private_http: bool = False
    mail_relay_url: str = ""
    mail_relay_secret: SecretStr | None = None
    mail_relay_ca_file: Path | None = None
    auth_mode: str = "zoj"
    auth_api_url: str = ""
    auth_bridge_secret: SecretStr | None = None
    auth_ca_file: Path | None = None
    sso_api_url: str = ""
    sso_public_origin: str = "https://sso.zoj.kr"
    sso_client_secret: SecretStr | None = None
    sso_ca_file: Path | None = None
    sso_cookie_domain: str | None = None

    @field_validator(
        "core_judge_ca_file", "zoj_ca_file", "problems_ca_file", "mail_relay_ca_file",
        "auth_ca_file", "sso_ca_file", mode="before",
    )
    @classmethod
    def optional_ca(cls, value):
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_production(self):
        if self.judge_cache_enabled and not self.core_judge_api_url:
            raise ValueError("Editor cache delivery requires Core Judge")
        if self.execution_transport is None:
            self.execution_transport = "agent"
        if self.env not in {"development", "test", "production"}:
            raise ValueError("Unknown EDITOR_ENV")
        if self.mail_mode not in {"console", "smtp", "zoj"}:
            raise ValueError("EDITOR_MAIL_MODE must be console, smtp or zoj")
        if self.auth_mode not in {"local", "zoj", "sso"}:
            raise ValueError("EDITOR_AUTH_MODE must be local, zoj or sso")
        if not 1 <= self.judge_concurrency <= 6:
            raise ValueError("EDITOR_JUDGE_CONCURRENCY must be 1 to 6")
        if self.judge_backend == "zoj" and not (self.zoj_api_url or self.core_judge_api_url):
            raise ValueError("ZOJ judging requires EDITOR_CORE_JUDGE_API_URL or EDITOR_ZOJ_API_URL")
        if self.auth_mode == "zoj":
            target = urlsplit(self.auth_api_url)
            if target.scheme not in {"http","https"} or not target.hostname or target.username or target.password or target.query or target.fragment or target.path.rstrip('/') != '/api':
                raise ValueError("Set a fixed EDITOR_AUTH_API_URL ending in /api")
            if not self.auth_bridge_secret or len(self.auth_bridge_secret.get_secret_value()) < 32:
                raise ValueError("Set a separate EDITOR_AUTH_BRIDGE_SECRET of at least 32 characters")
            if self.env == "production" and target.scheme != "https":
                raise ValueError("Production shared authentication requires HTTPS")
        if self.auth_mode == "sso":
            target = urlsplit(self.sso_api_url)
            origin = urlsplit(self.sso_public_origin)
            if not _http_endpoint(target) or target.path.rstrip("/") != "/api":
                raise ValueError("Set a fixed EDITOR_SSO_API_URL ending in /api")
            if not _http_endpoint(origin) or origin.path not in {"", "/"}:
                raise ValueError("EDITOR_SSO_PUBLIC_ORIGIN must be an HTTP(S) origin")
            if self.env == "production" and (target.scheme != "https" or origin.scheme != "https"):
                raise ValueError("Production SSO requires HTTPS")
            if (not self.sso_client_secret or len(self.sso_client_secret.get_secret_value()) < 32
                    or self.sso_client_secret in (self.zoj_bridge_secret, self.auth_bridge_secret,
                                                  self.mail_relay_secret)):
                raise ValueError("Set a separate EDITOR_SSO_CLIENT_SECRET of at least 32 characters")
        if self.mail_mode == "zoj" and self.auth_mode == "local":
            mail_target = urlsplit(self.mail_relay_url)
            if mail_target.scheme not in {"http", "https"} or not mail_target.hostname or mail_target.username or mail_target.password or mail_target.query or mail_target.fragment or mail_target.path.rstrip("/") != "/api":
                raise ValueError("Set a fixed EDITOR_MAIL_RELAY_URL ending in /api")
            if not self.mail_relay_secret or len(self.mail_relay_secret.get_secret_value()) < 32:
                raise ValueError("Set EDITOR_MAIL_RELAY_SECRET of at least 32 characters")
            if self.env == "production" and mail_target.scheme != "https":
                raise ValueError("Production mail transport requires HTTPS")
        if self.core_judge_api_url or self.core_judge_token or self.core_judge_ca_file:
            core_target = urlsplit(self.core_judge_api_url)
            if not _http_endpoint(core_target) or core_target.path.rstrip("/") != "/api":
                raise ValueError("Set EDITOR_CORE_JUDGE_API_URL ending in /api")
            if not self.core_judge_token or len(self.core_judge_token.get_secret_value()) < 32:
                raise ValueError("Set a separate EDITOR_CORE_JUDGE_TOKEN of at least 32 characters")
            if self.env == "production" and core_target.scheme != "https":
                raise ValueError("Production Core Judge transport requires HTTPS")
        if self.zoj_api_url:
            target = urlsplit(self.zoj_api_url)
            if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password or target.query or target.fragment or target.path.rstrip("/") != "/api":
                raise ValueError("EDITOR_ZOJ_API_URL must be a fixed HTTP(S) URL ending in /api")
            if self.env == "production" and target.scheme != "https":
                raise ValueError("Production ZOJ transport requires HTTPS")
            if not self.zoj_bridge_secret or len(self.zoj_bridge_secret.get_secret_value()) < 32:
                raise ValueError("Set a separate ZOJ bridge secret of at least 32 characters")
        if self.problems_api_url or self.problems_bridge_secret:
            target = urlsplit(self.problems_api_url)
            if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password or target.query or target.fragment or target.path.rstrip("/") != "/api":
                raise ValueError("EDITOR_PROBLEMS_API_URL must be a fixed HTTP(S) URL ending in /api")
            if self.env == "production" and target.scheme != "https" and not (
                self.problems_allow_private_http and _problems_lan_target(target)
            ):
                raise ValueError("Production Problems transport requires HTTPS")
            if (not self.problems_bridge_secret or len(self.problems_bridge_secret.get_secret_value()) < 32
                    or self.problems_bridge_secret in (self.zoj_bridge_secret, self.auth_bridge_secret,
                                                        self.mail_relay_secret, self.sso_client_secret,
                                                        self.core_judge_token)):
                raise ValueError("Set a separate EDITOR_PROBLEMS_BRIDGE_SECRET of at least 32 characters")
        origin = urlsplit(self.zoj_public_origin)
        if origin.scheme not in {"http", "https"} or not origin.hostname or origin.username or origin.password or origin.path not in {"", "/"} or origin.query or origin.fragment:
            raise ValueError("EDITOR_ZOJ_PUBLIC_ORIGIN must be an HTTP(S) origin")
        problems_origin = urlsplit(self.problems_public_origin)
        if problems_origin.scheme not in {"http", "https"} or not problems_origin.hostname or problems_origin.username or problems_origin.password or problems_origin.path not in {"", "/"} or problems_origin.query or problems_origin.fragment:
            raise ValueError("EDITOR_PROBLEMS_PUBLIC_ORIGIN must be an HTTP(S) origin")
        if self.env == "production":
            if self.execution_transport != "agent":
                raise ValueError("Production Editor executes tools only on authorized judge agents")
            if not (self.zoj_api_url or self.core_judge_api_url):
                raise ValueError("Production agent transport requires a judge API URL")
            if not self.public_origin.startswith("https://"):
                raise ValueError("Production requires HTTPS")
            if self.auth_mode not in {"zoj", "sso"}:
                raise ValueError("Production Editor requires shared ZOJ authentication")
            if len(self.session_secret) < 32 or "development-secret" in self.session_secret or "replace-with" in self.session_secret:
                raise ValueError("Set a random production session secret")
            if not self.database_url.startswith("postgresql"):
                raise ValueError("Production requires PostgreSQL")
        return self


def _http_endpoint(url):
    return (url.scheme in {"http", "https"} and bool(url.hostname)
            and url.username is None and url.password is None and not url.query and not url.fragment)


def _problems_lan_target(url):
    """An explicit opt-in is limited to the fixed service VM LAN, never DNS names."""
    try:
        return url.scheme == "http" and ip_address(url.hostname) in ip_network("10.10.10.0/24")
    except ValueError:
        return False


@lru_cache
def get_settings() -> Settings:
    return Settings()
