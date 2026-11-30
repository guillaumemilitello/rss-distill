"""Security helpers and operational status builders for the web server."""

import hmac
import os
from pathlib import Path

from fastapi import Request

from rss_distill.config import AppConfig
from rss_distill.container import AppContainer
from rss_distill.domain import (
    DiagnosticsView,
    FailingFeedSummary,
    HeaderStatus,
    HealthStatus,
)
from rss_distill.logging_config import get_recent_logs
from rss_distill.pipeline import is_run_in_progress
from rss_distill.ports import RepositoryError
from rss_distill.version import get_git_sha

SESSION_COOKIE_NAME = "rss_distill_session"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True if host is a local loopback address."""
    return host.strip().lower() in _LOOPBACK_HOSTS


def validate_server_security(host: str, token: str | None = None) -> str | None:
    """Return configured token if set; raise RuntimeError on non-loopback without token."""
    resolved = (token if token is not None else os.environ.get("RSS_DISTILL_TOKEN", "")).strip()
    if not is_loopback_host(host) and not resolved:
        raise RuntimeError(
            f"Refusing to bind non-loopback host '{host}' without RSS_DISTILL_TOKEN set."
        )
    return resolved or None


def extract_request_token(request: Request) -> str | None:
    """Extract auth token from Authorization Bearer, X-RSS-Distill-Token header, or cookie."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    header_token = request.headers.get("x-rss-distill-token")
    if header_token:
        return header_token.strip()
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_token:
        return cookie_token.strip()
    return None


def tokens_match(provided: str | None, expected: str) -> bool:
    """Constant-time comparison of an incoming token against RSS_DISTILL_TOKEN."""
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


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


def build_header_status(container: AppContainer) -> HeaderStatus:
    """Assemble compact header status for all web pages."""
    runs = container.repository.list_runs(limit=1)
    feeds = container.repository.list_feeds()
    failing = [f for f in feeds if f.consecutive_failures > 0]
    return HeaderStatus(
        last_run=runs[0] if runs else None,
        next_run_at=container.scheduler.next_run_at(),
        run_in_progress=is_run_in_progress(),
        failing_feeds=failing,
        active_llm=active_llm_label(container.config),
        unread_count=container.repository.count_unread_articles(),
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
        run_in_progress=is_run_in_progress(),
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
