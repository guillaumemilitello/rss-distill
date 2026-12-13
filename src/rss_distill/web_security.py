"""Security helpers, admin bootstrap, QR rendering, and operational status builders."""

import io
import ipaddress
import os
import threading
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse

import segno
from fastapi import Request

from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher
from rss_distill.config import AppConfig, AuthConfig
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

HOST_SESSION_COOKIE_NAME = "__Host-rss_distill_session"
HOST_MFA_COOKIE_NAME = "__Host-rss_distill_mfa"
HOST_CSRF_COOKIE_NAME = "__Host-rss_distill_csrf"

BOOTSTRAP_CREDENTIALS_FILENAME = ".bootstrap_admin_credentials"

DEFAULT_ADMIN_EMAIL = "admin@rss-distill.local"
ADMIN_EMAIL_ENV = "RSS_DISTILL_ADMIN_EMAIL"
ADMIN_PASSWORD_ENV = "RSS_DISTILL_ADMIN_PASSWORD"  # noqa: S105

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True if host is a local loopback address."""
    return host.strip().lower() in _LOOPBACK_HOSTS


def cookie_names(secure: bool) -> tuple[str, str, str]:
    """Return (session, mfa, csrf) cookie names, using __Host- prefix when secure."""
    if secure:
        return HOST_SESSION_COOKIE_NAME, HOST_MFA_COOKIE_NAME, HOST_CSRF_COOKIE_NAME
    return SESSION_COOKIE_NAME, MFA_COOKIE_NAME, CSRF_COOKIE_NAME


def get_cookie_value(request: Request, plain_name: str, host_name: str) -> str:
    """Read a cookie preferring __Host- prefixed name when present."""
    val = request.cookies.get(host_name)
    if val:
        return val.strip()
    return (request.cookies.get(plain_name) or "").strip()


def _parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw:
        return None
    cleaned = raw.strip().split("%", 1)[0]
    if not cleaned:
        return None
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def is_trusted_proxy(client_host: str | None, trusted_proxies: Sequence[str]) -> bool:
    """Return True if client_host is a valid IP contained in any trusted_proxies CIDR/IP."""
    addr = _parse_ip(client_host)
    if addr is None:
        return False
    for entry in trusted_proxies:
        try:
            net = ipaddress.ip_network(entry.strip(), strict=False)
        except ValueError:
            continue
        if addr in net:
            return True
    return False


def require_secret_cipher(container: AppContainer) -> SecretCipher:
    """Return the container's SecretCipher or construct AesGcmSecretCipher (strict env check)."""
    if container.secret_cipher is not None:
        return container.secret_cipher
    return AesGcmSecretCipher()


def write_bootstrap_credentials_file(db_path: str, email: str, password: str) -> Path:
    """Write initial bootstrap admin credentials to a 0600 file beside the database."""
    parent = Path(db_path).parent if db_path and db_path != ":memory:" else Path()
    parent.mkdir(parents=True, exist_ok=True)
    cred_path = parent / BOOTSTRAP_CREDENTIALS_FILENAME
    cred_path.write_text(f"email={email}\npassword={password}\n", encoding="utf-8")
    if os.name != "nt":
        cred_path.chmod(0o600)
    return cred_path


def remove_bootstrap_credentials_file(db_path: str) -> None:
    """Remove the bootstrap admin credentials file once the admin updates credentials."""
    parent = Path(db_path).parent if db_path and db_path != ":memory:" else Path()
    cred_path = parent / BOOTSTRAP_CREDENTIALS_FILENAME
    cred_path.unlink(missing_ok=True)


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


def is_secure_request(
    request: Request,
    *,
    trust_proxy_headers: bool = True,
    trusted_proxies: Sequence[str] = (),
) -> bool:
    """Return True if the request arrived over HTTPS (directly or via a trusted proxy)."""
    if request.url.scheme == "https":
        return True
    client_host = request.client.host if request.client else None
    if trust_proxy_headers and is_trusted_proxy(client_host, trusted_proxies):
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def extract_client_ip(
    request: Request,
    *,
    trust_proxy_headers: bool = True,
    trusted_proxies: Sequence[str] = (),
) -> str:
    """Return best-effort client IP, walking X-Forwarded-For right-to-left past trusted proxies."""
    client_host = request.client.host if request.client else ""
    if trust_proxy_headers and is_trusted_proxy(client_host, trusted_proxies):
        raw_xff = request.headers.get("x-forwarded-for", "")
        if raw_xff:
            hops = [part.strip() for part in raw_xff.split(",") if part.strip()]
            valid_hops: list[str] = []
            for hop in hops:
                parsed = _parse_ip(hop)
                if parsed is not None:
                    valid_hops.append(str(parsed))
            for hop_ip in reversed(valid_hops):
                if not is_trusted_proxy(hop_ip, trusted_proxies):
                    return hop_ip
            if valid_hops:
                return valid_hops[0]
    return client_host


def resolve_public_origin(request: Request, auth_cfg: AuthConfig) -> str:
    """Resolve the public http(s)://host[:port] origin for WebAuthn and invite links."""
    if auth_cfg.public_origin:
        return auth_cfg.public_origin
    client_host = request.client.host if request.client else None
    secure = is_secure_request(
        request,
        trust_proxy_headers=auth_cfg.trust_proxy_headers,
        trusted_proxies=auth_cfg.trusted_proxies,
    )
    scheme = "https" if secure else "http"
    fwd_host = ""
    if auth_cfg.trust_proxy_headers and is_trusted_proxy(client_host, auth_cfg.trusted_proxies):
        fwd_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip().lower()
    host = fwd_host or request.headers.get("host", "").strip().lower() or request.url.netloc.lower()
    if not host:
        host = "localhost"
    return f"{scheme}://{host}"


def resolve_webauthn_rp_id(request: Request, auth_cfg: AuthConfig) -> str:
    """Resolve the WebAuthn Relying Party ID (bare lowercase hostname)."""
    if auth_cfg.webauthn_rp_id:
        return auth_cfg.webauthn_rp_id
    origin = resolve_public_origin(request, auth_cfg)
    hostname = urlparse(origin).hostname
    return (hostname or "localhost").lower()


def verify_same_origin(
    request: Request,
    *,
    trust_proxy_headers: bool = True,
    trusted_proxies: Sequence[str] = (),
) -> bool:
    """Verify Sec-Fetch-Site / Origin / Referer on state-changing requests."""
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "none"}:
        return False

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    if origin is not None and origin.strip().lower() == "null":
        return False

    candidate = origin or referer
    if not candidate:
        return True

    parsed = urlparse(candidate)
    if not parsed.netloc:
        return False

    client_host = request.client.host if request.client else None
    fwd_host = ""
    if trust_proxy_headers and is_trusted_proxy(client_host, trusted_proxies):
        fwd_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip().lower()
    expected_host = fwd_host or request.headers.get("host", "").strip().lower()
    if not expected_host:
        return False
    return parsed.netloc.lower() == expected_host


def safe_local_redirect(target: str | None, default: str = "/") -> str:
    """Validate that a redirect target is a safe local path (no scheme, host, or CRLF)."""
    if not target:
        return default
    if any(ch in target for ch in ("\r", "\n", "\x00")):
        return default
    if not target.startswith("/") or target.startswith(("//", "/\\")):
        return default
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return default
    return target


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter with bounded key capacity."""

    def __init__(self, max_requests: int, window_seconds: int, max_keys: int = 4096) -> None:
        self._max_requests = max(1, max_requests)
        self._window_seconds = max(1, window_seconds)
        self._max_keys = max(1, max_keys)
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._ops = 0

    def allow(self, key: str, now: float | None = None) -> bool:
        """Record an attempt for key if under limit; return True if allowed."""
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window_seconds
        with self._lock:
            self._ops += 1
            if self._ops % 256 == 0 or len(self._buckets) > self._max_keys:
                self._evict_expired(cutoff)
            dq = self._buckets.get(key)
            if dq is None:
                if len(self._buckets) >= self._max_keys:
                    oldest_key = next(iter(self._buckets))
                    self._buckets.pop(oldest_key, None)
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self._max_requests:
                return False
            dq.append(ts)
            return True

    def _evict_expired(self, cutoff: float) -> None:
        stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for k in stale:
            self._buckets.pop(k, None)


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
