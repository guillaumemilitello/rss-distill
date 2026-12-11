"""Security helpers, admin bootstrap, QR rendering, and operational status builders."""

import io
import os
from pathlib import Path
from urllib.parse import urlparse

import segno
from fastapi import Request

from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher
from rss_distill.config import AppConfig
from rss_distill.container import AppContainer
from rss_distill.core.auth import generate_strong_password, normalize_email
from rss_distill.domain import (
    AuthUser,
    DiagnosticsView,
    FailingFeedSummary,
    HeaderStatus,
    HealthStatus,
)
from rss_distill.logging_config import get_recent_logs
from rss_distill.pipeline import get_refreshing_feed_ids, is_run_in_progress
from rss_distill.ports import Clock, PasswordHasher, Repository, RepositoryError, SecretCipher
from rss_distill.version import get_git_sha

SESSION_COOKIE_NAME = "rss_distill_session"
MFA_COOKIE_NAME = "rss_distill_mfa"
CSRF_COOKIE_NAME = "rss_distill_csrf"

DEFAULT_ADMIN_EMAIL = "admin@rss-distill.local"
ADMIN_EMAIL_ENV = "RSS_DISTILL_ADMIN_EMAIL"
ADMIN_PASSWORD_ENV = "RSS_DISTILL_ADMIN_PASSWORD"  # noqa: S105

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True if host is a local loopback address."""
    return host.strip().lower() in _LOOPBACK_HOSTS


def require_secret_cipher(container: AppContainer) -> SecretCipher:
    """Return the container's SecretCipher or construct AesGcmSecretCipher (strict env check)."""
    if container.secret_cipher is not None:
        return container.secret_cipher
    return AesGcmSecretCipher()


def ensure_default_admin(
    repo: Repository,
    hasher: PasswordHasher,
    clock: Clock,
) -> tuple[AuthUser, str | None]:
    """Ensure at least one admin user exists; return (primary_user, generated_password_or_None)."""
    existing = repo.get_primary_auth_user()
    if existing is not None:
        return existing, None

    raw_email = os.environ.get(ADMIN_EMAIL_ENV, "").strip() or DEFAULT_ADMIN_EMAIL
    try:
        email = normalize_email(raw_email)
    except ValueError:
        email = DEFAULT_ADMIN_EMAIL

    env_password = os.environ.get(ADMIN_PASSWORD_ENV, "").strip()
    if env_password:
        plaintext = env_password
        must_change = False
        generated_password: str | None = None
    else:
        plaintext = generate_strong_password()
        must_change = True
        generated_password = plaintext

    now = clock.now()
    with repo.transaction():
        user = repo.create_auth_user(
            email=email,
            password_hash=hasher.hash(plaintext),
            role="admin",
            created_at=now,
            display_name="Admin",
            must_change_password=must_change,
        )
        repo.migrate_legacy_article_states_to_user(user.id)
    return user, generated_password


def is_secure_request(request: Request, *, trust_proxy_headers: bool = True) -> bool:
    """Return True if the request arrived over HTTPS (directly or via trusted proxy)."""
    if request.url.scheme == "https":
        return True
    if trust_proxy_headers:
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def extract_client_ip(request: Request, *, trust_proxy_headers: bool = True) -> str:
    """Return best-effort client IP for session audit display."""
    if trust_proxy_headers:
        fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if fwd:
            return fwd
    return request.client.host if request.client else ""


def verify_same_origin(request: Request, *, trust_proxy_headers: bool = True) -> bool:
    """Verify Origin/Referer matches Host on state-changing requests (defense-in-depth CSRF)."""
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    candidate = origin or referer
    if not candidate:
        return True
    parsed = urlparse(candidate)
    if not parsed.netloc:
        return True
    expected_host = (
        request.headers.get("x-forwarded-host", "").split(",")[0].strip().lower()
        if trust_proxy_headers
        else ""
    ) or request.headers.get("host", "").strip().lower()
    if not expected_host:
        return True
    return parsed.netloc.lower() == expected_host


def render_qr_svg(uri: str) -> str:
    """Render an inline SVG QR code for authenticator app enrollment."""
    qr = segno.make(uri, error="M")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", xmldecl=False, scale=5, border=2, dark="#111827", light="#ffffff")
    return buf.getvalue().decode("utf-8")


def render_qr_terminal(uri: str) -> str:
    """Render a compact Unicode QR code for CLI setup output."""
    qr = segno.make(uri, error="M")
    buf = io.StringIO()
    qr.terminal(out=buf, compact=True)
    return buf.getvalue()


def active_llm_label(config: AppConfig) -> str:
    """Return a concise human-readable label for the active LLM configuration."""
    if not config.llm.enabled or config.llm.orchestration == "passthrough":
        return "passthrough"
    if config.llm.orchestration == "multi_stage":
        triage_name = config.llm.routing.triage[0] if config.llm.routing.triage else None
        comp_name = config.llm.routing.compress[0] if config.llm.routing.compress else None
        triage_prof = config.llm.models.get(triage_name) if triage_name else None
        comp_prof = config.llm.models.get(comp_name) if comp_name else None
        if triage_prof and comp_prof:
            return f"{triage_prof.provider}:{triage_prof.model} -> {comp_prof.model}"
    comp_name = config.llm.routing.compress[0] if config.llm.routing.compress else None
    comp_prof = config.llm.models.get(comp_name) if comp_name else None
    if comp_prof:
        return f"{comp_prof.provider}:{comp_prof.model}"
    return config.llm.orchestration


def build_header_status(container: AppContainer, *, user_id: int | None = None) -> HeaderStatus:
    """Assemble compact header status for the navigation bar unread badge."""
    return HeaderStatus(
        run_in_progress=is_run_in_progress() or bool(get_refreshing_feed_ids()),
        unread_count=container.repository.count_unread_articles(user_id=user_id),
        saved_count=container.repository.count_saved_articles(user_id=user_id),
    )


def build_health_status(container: AppContainer) -> HealthStatus:
    """Assemble JSON health payload for GET /healthz."""
    db_ok = True
    runs = []
    failing_summaries: list[FailingFeedSummary] = []
    try:
        runs = container.repository.list_runs(limit=1)
        feeds = container.repository.list_feeds()
        failing_summaries = [
            FailingFeedSummary(
                name=f.name,
                url=f.url,
                consecutive_failures=f.consecutive_failures,
                last_error=f.last_error,
            )
            for f in feeds
            if f.consecutive_failures > 0
        ]
    except RepositoryError:
        db_ok = False

    last_run = runs[0] if runs else None
    is_degraded = (
        (not db_ok)
        or bool(failing_summaries)
        or (last_run is not None and last_run.status == "failed")
    )
    return HealthStatus(
        status="degraded" if is_degraded else "ok",
        db_ok=db_ok,
        run_in_progress=is_run_in_progress() or bool(get_refreshing_feed_ids()),
        last_run=last_run,
        next_run_at=container.scheduler.next_run_at(),
        failing_feeds=failing_summaries,
        active_llm=active_llm_label(container.config),
        git_sha=get_git_sha(),
    )


def _file_size(path_str: str | None) -> int:
    if not path_str or path_str == ":memory:":
        return 0
    path = Path(path_str)
    return path.stat().st_size if path.exists() else 0


def build_diagnostics_view(
    container: AppContainer,
    *,
    level: str = "ALL",
    query: str = "",
) -> DiagnosticsView:
    """Assemble live logs, runs, feed health, article audit, and storage sizes."""
    return DiagnosticsView(
        logs=get_recent_logs(level=level, search=query, limit=200),
        runs=container.repository.list_runs(limit=20),
        feeds=container.repository.list_feeds(),
        recent_articles=container.repository.list_recent_articles(limit=50),
        article_counts=container.repository.count_articles_by_status(),
        db_size_bytes=_file_size(container.config.server.db_path),
        log_file_size_bytes=_file_size(container.config.logging.file_path),
        log_level=container.config.logging.level,
        active_llm=active_llm_label(container.config),
    )
