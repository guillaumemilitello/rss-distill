"""Web authentication middleware, RBAC, TOTP 2FA, passkeys, invites, and security routes."""

import asyncio
import base64
import json
import secrets
from collections.abc import Callable
from datetime import timedelta
from typing import Any, TypeVar
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from rss_distill.container import AppContainer
from rss_distill.core.auth import (
    build_otpauth_uri,
    compute_lockout_until,
    generate_opaque_token,
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    hash_token,
    normalize_email,
    validate_password_strength,
    verify_recovery_code,
    verify_totp_code,
)
from rss_distill.domain import AuthSession, AuthUser, UserRole
from rss_distill.ports import PasskeyError, PasswordHasher, SecretCipher
from rss_distill.web_forms import parse_form_body
from rss_distill.web_security import (
    CSRF_COOKIE_NAME,
    HOST_CSRF_COOKIE_NAME,
    HOST_MFA_COOKIE_NAME,
    HOST_SESSION_COOKIE_NAME,
    MFA_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    SlidingWindowRateLimiter,
    build_header_status,
    cookie_names,
    extract_client_ip,
    get_cookie_value,
    is_secure_request,
    remove_bootstrap_credentials_file,
    render_qr_svg,
    resolve_public_origin,
    resolve_webauthn_rp_id,
    verify_same_origin,
)

_T = TypeVar("_T")

_STATIC_OR_PROBE_PATHS = frozenset(
    {
        "/healthz",
        "/favicon.svg",
        "/favicon.ico",
        "/favicon-32x32.png",
        "/apple-touch-icon.png",
        "/icon-192.png",
        "/icon-512.png",
        "/icon-maskable-192.png",
        "/icon-maskable-512.png",
        "/site.webmanifest",
        "/sw.js",
    }
)
_PUBLIC_PATHS = _STATIC_OR_PROBE_PATHS | frozenset(
    {
        "/login",
        "/login/totp",
        "/login/passkey/options",
        "/login/passkey/verify",
    }
)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ADMIN_PATH_PREFIXES = (
    "/diagnostics",
    "/refresh",
    "/settings/feeds",
    "/settings/groups",
    "/settings/backups",
    "/settings/update",
    "/settings/keywords",
    "/settings/users",
)
_SELF_CSRF_HANDLED_PATHS = frozenset({"/login", "/login/totp"})
_MAX_BODY_DEFAULT = 64 * 1024
_MAX_BODY_UPLOAD = 2 * 1024 * 1024


class _PayloadTooLargeError(Exception):
    """Raised when a streaming request body exceeds the route's size limit."""


class _HashOverloadError(Exception):
    """Raised when password hashing concurrency limit times out."""


def current_user(request: Request) -> AuthUser | None:
    """Return the authenticated AuthUser attached by middleware, or None."""
    user = getattr(request.state, "user", None)
    return user if isinstance(user, AuthUser) else None


def current_user_id(request: Request) -> int | None:
    """Return the authenticated user's ID, or None if auth is disabled in tests."""
    user = current_user(request)
    return user.id if user is not None else None


def current_session(request: Request) -> AuthSession | None:
    """Return the active AuthSession attached by middleware, or None."""
    sess = getattr(request.state, "session", None)
    return sess if isinstance(sess, AuthSession) else None


def current_csrf_token(request: Request) -> str:
    """Return the per-request CSRF token attached by middleware, or empty string."""
    tok = getattr(request.state, "csrf_token", "")
    return tok if isinstance(tok, str) else ""


def current_csp_nonce(request: Request) -> str:
    """Return the per-request CSP nonce attached by middleware, or empty string."""
    nonce = getattr(request.state, "csp_nonce", "")
    return nonce if isinstance(nonce, str) else ""


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return request.method == "GET" and "text/html" in accept


def _is_public_path(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/invite/")


def _is_admin_only_request(request: Request) -> bool:
    path = request.url.path
    if any(path.startswith(prefix) for prefix in _ADMIN_PATH_PREFIXES):
        return True
    if path == "/settings":
        sec = request.query_params.get("section", "")
        return sec not in {"", "appearance", "security"}
    return False


def _is_mfa_enrollment_allowed(request: Request, user: AuthUser) -> bool:
    path = request.url.path
    if path == "/logout" or path.startswith(("/settings/security", "/api/auth/passkey/")):
        return True
    if path == "/settings":
        sec = request.query_params.get("section", "")
        if sec == "security" or (not sec and user.role == "user"):
            return True
    return False


def _build_csp_header(csp_nonce: str) -> str:
    nonce_part = f" 'nonce-{csp_nonce}'" if csp_nonce else ""
    return (
        "default-src 'self'; "
        f"script-src 'self'{nonce_part}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "worker-src 'self'; "
        "manifest-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    )


def _apply_security_headers(
    resp: Response,
    *,
    secure: bool,
    csp_nonce: str,
    path: str,
) -> None:
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    resp.headers["Content-Security-Policy"] = _build_csp_header(csp_nonce)
    if secure:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if path.startswith(("/login", "/invite", "/settings", "/diagnostics")):
        resp.headers["Cache-Control"] = "no-store"


def _set_session_cookie(
    resp: Response,
    raw_token: str,
    *,
    remember_me: bool,
    session_days: int,
    secure: bool,
) -> None:
    sess_name, _, _ = cookie_names(secure)
    resp.set_cookie(
        sess_name,
        raw_token,
        max_age=(session_days * 86400) if remember_me else None,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _clear_auth_cookies(resp: Response) -> None:
    for name in (
        SESSION_COOKIE_NAME,
        HOST_SESSION_COOKIE_NAME,
        MFA_COOKIE_NAME,
        HOST_MFA_COOKIE_NAME,
    ):
        resp.delete_cookie(name, path="/")


def _issue_csrf_pair(cipher: SecretCipher) -> str:
    return cipher.sign_csrf(generate_opaque_token())


_DEFAULT_CSRF_MAX_AGE = 30 * 86400


def _set_csrf_cookie(
    resp: Response,
    token: str,
    *,
    secure: bool,
    max_age: int = _DEFAULT_CSRF_MAX_AGE,
) -> None:
    _, _, csrf_name = cookie_names(secure)
    resp.set_cookie(
        csrf_name,
        token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _is_binary_asset_path(path: str) -> bool:
    return (
        path in _STATIC_OR_PROBE_PATHS
        or path.startswith("/api/icons/")
        or path.endswith("/image")
        or "/images/" in path
    )


def _verify_csrf_token(request: Request, candidate: str | None, cipher: SecretCipher) -> bool:
    cookie_token = get_cookie_value(request, CSRF_COOKIE_NAME, HOST_CSRF_COOKIE_NAME)
    if not candidate or not cookie_token:
        return False
    if not secrets.compare_digest(candidate, cookie_token):
        return False
    return cipher.verify_csrf(candidate)


def _qr_data_uri(uri: str) -> str:
    svg_bytes = render_qr_svg(uri).encode("utf-8")
    b64 = base64.b64encode(svg_bytes).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"


def build_security_context(
    container: AppContainer,
    user: AuthUser,
    session: AuthSession | None,
    cipher: SecretCipher,
    *,
    recovery_codes: list[str] | None = None,
) -> dict[str, Any]:
    """Assemble template context for Settings -> Security."""
    pending_secret: str | None = None
    pending_qr_uri: str | None = None
    if not user.totp_enabled and user.totp_secret_enc:
        try:
            pending_secret = cipher.decrypt(user.totp_secret_enc, aad=f"totp:user:{user.id}")
            otp_uri = build_otpauth_uri(
                pending_secret,
                user.email,
                issuer=container.config.auth.totp_issuer,
            )
            pending_qr_uri = _qr_data_uri(otp_uri)
        except ValueError:
            pending_secret = None
    passkeys = container.repository.list_passkeys(user.id)
    return {
        "sessions": container.repository.list_sessions(user.id),
        "current_session_id": session.id if session is not None else None,
        "unused_recovery_count": len(container.repository.list_unused_recovery_codes(user.id)),
        "pending_totp_secret": pending_secret,
        "pending_totp_qr_data_uri": pending_qr_uri,
        "recovery_codes": recovery_codes or [],
        "passkeys": passkeys,
        "passkey_available": container.passkey_verifier is not None,
        "require_mfa_pending": (
            container.config.auth.require_mfa and not user.totp_enabled and len(passkeys) == 0
        ),
    }


def build_users_context(
    container: AppContainer,
    *,
    new_invite_url: str | None = None,
) -> dict[str, Any]:
    """Assemble template context for Settings -> Users (admin only)."""
    now = container.clock.now()
    users = container.repository.list_auth_users()
    passkey_counts = {u.id: container.repository.count_passkeys(u.id) for u in users}
    return {
        "users": users,
        "passkey_counts": passkey_counts,
        "pending_invites": container.repository.list_pending_invites(now),
        "new_invite_url": new_invite_url,
    }


class MaxBodySizeMiddleware:
    """Pure ASGI middleware enforcing per-route request body size limits before buffering."""

    def __init__(self, app: Any, *, state: dict[str, AppContainer]) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        limit = (
            _MAX_BODY_UPLOAD
            if path.startswith(("/settings/feeds", "/settings/groups"))
            else _MAX_BODY_DEFAULT
        )

        raw_headers: list[tuple[bytes, bytes]] = scope.get("headers", [])
        for name, value in raw_headers:
            if name.lower() == b"content-length":
                try:
                    cl = int(value.decode("latin-1"))
                except ValueError:
                    cl = -1
                if cl > limit:
                    await self._send_413(scope, send, path)
                    return
                break

        received = 0

        async def limited_receive() -> dict[str, Any]:
            nonlocal received
            message: dict[str, Any] = await receive()
            if message["type"] == "http.request":
                body: bytes = message.get("body", b"")
                received += len(body)
                if received > limit:
                    raise _PayloadTooLargeError()
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _PayloadTooLargeError:
            await self._send_413(scope, send, path)

    async def _send_413(self, scope: dict[str, Any], send: Any, path: str) -> None:
        cur = self.state["container"]
        req = Request(scope)
        secure = is_secure_request(
            req,
            trust_proxy_headers=cur.config.auth.trust_proxy_headers,
            trusted_proxies=cur.config.auth.trusted_proxies,
        )
        resp = JSONResponse(status_code=413, content={"detail": "Request body too large"})
        _apply_security_headers(
            resp,
            secure=secure,
            csp_nonce=secrets.token_urlsafe(16),
            path=path,
        )
        await resp(scope, _empty_receive, send)


async def _empty_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def register_auth(
    app: FastAPI,
    state: dict[str, AppContainer],
    *,
    hasher: PasswordHasher,
    cipher: SecretCipher,
    require_auth: bool,
) -> None:
    """Register security middleware, auth/passkey/invite routes, and Settings Security/Users."""
    initial_cfg = state["container"].config.auth
    ip_rate_limiter = SlidingWindowRateLimiter(
        max_requests=initial_cfg.login_rate_limit_per_minute,
        window_seconds=60,
    )
    account_rate_limiter = SlidingWindowRateLimiter(
        max_requests=initial_cfg.login_rate_limit_per_minute,
        window_seconds=60,
    )
    hash_semaphore = asyncio.Semaphore(initial_cfg.max_concurrent_password_hashes)

    async def _run_hash_op(fn: Callable[..., _T], *args: Any) -> _T:
        try:
            await asyncio.wait_for(hash_semaphore.acquire(), timeout=5.0)
        except TimeoutError as exc:
            raise _HashOverloadError() from exc
        try:
            return await asyncio.to_thread(fn, *args)
        finally:
            hash_semaphore.release()

    @app.exception_handler(_PayloadTooLargeError)
    async def _handle_413(request: Request, _exc: _PayloadTooLargeError) -> JSONResponse:
        cur = state["container"]
        secure = is_secure_request(
            request,
            trust_proxy_headers=cur.config.auth.trust_proxy_headers,
            trusted_proxies=cur.config.auth.trusted_proxies,
        )
        resp = JSONResponse(status_code=413, content={"detail": "Request body too large"})
        _apply_security_headers(
            resp,
            secure=secure,
            csp_nonce=current_csp_nonce(request) or secrets.token_urlsafe(16),
            path=request.url.path,
        )
        return resp

    @app.exception_handler(_HashOverloadError)
    async def _handle_503(request: Request, _exc: _HashOverloadError) -> JSONResponse:
        cur = state["container"]
        secure = is_secure_request(
            request,
            trust_proxy_headers=cur.config.auth.trust_proxy_headers,
            trusted_proxies=cur.config.auth.trusted_proxies,
        )
        resp = JSONResponse(
            status_code=503, content={"detail": "Authentication service busy; try again."}
        )
        _apply_security_headers(
            resp,
            secure=secure,
            csp_nonce=current_csp_nonce(request) or secrets.token_urlsafe(16),
            path=request.url.path,
        )
        return resp

    async def _read_fields(request: Request) -> dict[str, str]:
        raw_body = await request.body()
        return parse_form_body(request.headers.get("content-type", ""), raw_body).fields

    def _client_ip(request: Request, cur: AppContainer) -> str:
        return extract_client_ip(
            request,
            trust_proxy_headers=cur.config.auth.trust_proxy_headers,
            trusted_proxies=cur.config.auth.trusted_proxies,
        )

    def _is_secure(request: Request, cur: AppContainer) -> bool:
        return is_secure_request(
            request,
            trust_proxy_headers=cur.config.auth.trust_proxy_headers,
            trusted_proxies=cur.config.auth.trusted_proxies,
        )

    def _rotate_session(
        request: Request,
        resp: Response,
        cur: AppContainer,
        user: AuthUser,
        sess: AuthSession | None,
        *,
        secure: bool,
    ) -> None:
        now = cur.clock.now()
        remember_me = sess.remember_me if sess is not None else True
        raw_session = generate_opaque_token()
        ttl = timedelta(days=cur.config.auth.session_days) if remember_me else timedelta(hours=24)
        with cur.repository.transaction():
            cur.repository.create_session(
                user_id=user.id,
                token_hash=hash_token(raw_session),
                remember_me=remember_me,
                user_agent=request.headers.get("user-agent", ""),
                ip_address=_client_ip(request, cur),
                created_at=now,
                expires_at=now + ttl,
            )
            if sess is not None:
                cur.repository.delete_session(sess.id, user.id)
        _set_session_cookie(
            resp,
            raw_session,
            remember_me=remember_me,
            session_days=cur.config.auth.session_days,
            secure=secure,
        )

    def _finalize_login_session(
        request: Request,
        user: AuthUser,
        *,
        remember_me: bool,
        redirect_to: str = "/",
    ) -> tuple[str, str, bool]:
        cur = state["container"]
        now = cur.clock.now()
        raw_session = generate_opaque_token()
        ttl = timedelta(days=cur.config.auth.session_days) if remember_me else timedelta(hours=24)
        with cur.repository.transaction():
            cur.repository.reset_auth_failures(user.id, now)
            cur.repository.create_session(
                user_id=user.id,
                token_hash=hash_token(raw_session),
                remember_me=remember_me,
                user_agent=request.headers.get("user-agent", ""),
                ip_address=_client_ip(request, cur),
                created_at=now,
                expires_at=now + ttl,
            )
        target = "/settings?section=security" if user.must_change_password else redirect_to
        return raw_session, target, _is_secure(request, cur)

    def _finalize_login(
        request: Request,
        user: AuthUser,
        *,
        remember_me: bool,
        redirect_to: str = "/",
    ) -> RedirectResponse:
        cur = state["container"]
        raw_session, target, secure = _finalize_login_session(
            request, user, remember_me=remember_me, redirect_to=redirect_to
        )
        resp = RedirectResponse(url=target, status_code=303)
        _set_session_cookie(
            resp,
            raw_session,
            remember_me=remember_me,
            session_days=cur.config.auth.session_days,
            secure=secure,
        )
        resp.delete_cookie(MFA_COOKIE_NAME, path="/")
        resp.delete_cookie(HOST_MFA_COOKIE_NAME, path="/")
        return resp

    @app.middleware("http")
    async def _auth_and_security_middleware(request: Request, call_next: Any) -> Any:
        cur = state["container"]
        trust_proxy = cur.config.auth.trust_proxy_headers
        trusted_proxies = cur.config.auth.trusted_proxies
        secure = is_secure_request(
            request, trust_proxy_headers=trust_proxy, trusted_proxies=trusted_proxies
        )
        path = request.url.path
        csp_nonce = secrets.token_urlsafe(16)
        request.state.csp_nonce = csp_nonce

        def _finish(resp: Response) -> Response:
            _apply_security_headers(resp, secure=secure, csp_nonce=csp_nonce, path=path)
            return resp

        if not require_auth:
            request.state.csrf_token = ""
            response: Response = await call_next(request)
            return _finish(response)

        csrf_max_age = cur.config.auth.session_days * 86400
        is_static_or_probe = path in _STATIC_OR_PROBE_PATHS
        need_set_csrf_cookie = False
        csrf_token = get_cookie_value(request, CSRF_COOKIE_NAME, HOST_CSRF_COOKIE_NAME)
        if not is_static_or_probe and (not csrf_token or not cipher.verify_csrf(csrf_token)):
            csrf_token = _issue_csrf_pair(cipher)
            need_set_csrf_cookie = True
        request.state.csrf_token = csrf_token if not is_static_or_probe else ""

        if request.method not in _SAFE_METHODS and not verify_same_origin(
            request, trust_proxy_headers=trust_proxy, trusted_proxies=trusted_proxies
        ):
            return _finish(
                JSONResponse(status_code=403, content={"detail": "Cross-origin forbidden"})
            )

        renewed_cookie: tuple[str, int] | None = None

        if path == "/healthz":
            raw_cookie = get_cookie_value(request, SESSION_COOKIE_NAME, HOST_SESSION_COOKIE_NAME)
            if raw_cookie:
                now = cur.clock.now()
                session = cur.repository.get_session_by_token_hash(hash_token(raw_cookie))
                if session is not None and session.expires_at > now:
                    user = cur.repository.get_auth_user_by_id(session.user_id)
                    if user is not None and user.is_active:
                        request.state.user = user
                        request.state.session = session
        elif not _is_public_path(path):
            raw_cookie = get_cookie_value(request, SESSION_COOKIE_NAME, HOST_SESSION_COOKIE_NAME)
            now = cur.clock.now()
            session = (
                cur.repository.get_session_by_token_hash(hash_token(raw_cookie))
                if raw_cookie
                else None
            )
            user = (
                cur.repository.get_auth_user_by_id(session.user_id) if session is not None else None
            )
            if session is None or session.expires_at <= now or user is None or not user.is_active:
                if _wants_html(request):
                    return _finish(RedirectResponse(url="/login", status_code=303))
                return _finish(JSONResponse(status_code=401, content={"detail": "Unauthorized"}))

            request.state.user = user
            request.state.session = session

            threshold = timedelta(minutes=cur.config.auth.session_renewal_threshold_minutes)
            if session.remember_me and (now - session.last_seen_at) >= threshold:
                new_exp = now + timedelta(days=cur.config.auth.session_days)
                with cur.repository.transaction():
                    cur.repository.touch_session(session.id, last_seen_at=now, expires_at=new_exp)
                renewed_cookie = (raw_cookie, cur.config.auth.session_days)

        if (
            request.method not in _SAFE_METHODS
            and path not in _SELF_CSRF_HANDLED_PATHS
            and not path.startswith("/invite/")
        ):
            candidate = request.headers.get("x-csrf-token", "").strip()
            if not candidate:
                ct = request.headers.get("content-type", "").lower()
                if "application/x-www-form-urlencoded" in ct or "multipart/form-data" in ct:
                    try:
                        raw_body = await request.body()
                        candidate = parse_form_body(
                            request.headers.get("content-type", ""), raw_body
                        ).fields.get("csrf_token", "")
                    except (ValueError, UnicodeEncodeError):
                        candidate = ""
            if not _verify_csrf_token(request, candidate, cipher):
                if "text/html" in request.headers.get("accept", ""):
                    return _finish(
                        HTMLResponse(
                            content=("<h1>403 Forbidden</h1><p>Invalid or missing CSRF token.</p>"),
                            status_code=403,
                        )
                    )
                return _finish(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "Invalid or missing CSRF token"},
                        headers={"X-CSRF-Error": "1"},
                    )
                )

        if not _is_public_path(path) and (auth_user := current_user(request)) is not None:
            user = auth_user

            if user.must_change_password and not (
                path in {"/logout", "/settings"} or path.startswith("/settings/security")
            ):
                if _wants_html(request):
                    return _finish(
                        RedirectResponse(url="/settings?section=security", status_code=303)
                    )
                return _finish(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "Password update required before continuing."},
                    )
                )

            if (
                cur.config.auth.require_mfa
                and not user.totp_enabled
                and cur.repository.count_passkeys(user.id) == 0
                and not _is_mfa_enrollment_allowed(request, user)
            ):
                if _wants_html(request):
                    return _finish(
                        RedirectResponse(url="/settings?section=security", status_code=303)
                    )
                return _finish(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "MFA enrollment required before continuing."},
                    )
                )

            if user.role != "admin" and _is_admin_only_request(request):
                if _wants_html(request):
                    return _finish(
                        HTMLResponse(
                            content="<h1>403 Forbidden</h1><p>Admin privileges required.</p>",
                            status_code=403,
                        )
                    )
                return _finish(JSONResponse(status_code=403, content={"detail": "Forbidden"}))

        response = await call_next(request)
        if not is_static_or_probe and request.method in _SAFE_METHODS:
            if need_set_csrf_cookie or renewed_cookie is not None:
                _, _, csrf_name = cookie_names(secure)
                if all(csrf_name not in hdr for hdr in response.headers.getlist("set-cookie")):
                    _set_csrf_cookie(response, csrf_token, secure=secure, max_age=csrf_max_age)
            if current_user(request) is not None and csrf_token and not _is_binary_asset_path(path):
                response.headers["X-CSRF-Token"] = csrf_token
        if renewed_cookie is not None:
            tok, days = renewed_cookie
            _set_session_cookie(response, tok, remember_me=True, session_days=days, secure=secure)
        return _finish(response)

    app.add_middleware(MaxBodySizeMiddleware, state=state)

    @app.get("/api/auth/csrf", response_model=None)
    def get_csrf_token(request: Request) -> JSONResponse:
        cur = state["container"]
        tok = current_csrf_token(request)
        if not tok:
            tok = _issue_csrf_pair(cipher)
            request.state.csrf_token = tok
        resp = JSONResponse(
            content={"csrf_token": tok},
            headers={"Cache-Control": "no-store"},
        )
        if require_auth:
            _set_csrf_cookie(
                resp,
                tok,
                secure=_is_secure(request, cur),
                max_age=cur.config.auth.session_days * 86400,
            )
        return resp

    @app.get("/login", response_class=HTMLResponse)
    def get_login(request: Request) -> HTMLResponse:
        cur = state["container"]
        csrf = current_csrf_token(request) or _issue_csrf_pair(cipher)
        resp = HTMLResponse(
            content=cur.renderer.render_login(
                csrf_token=csrf,
                csp_nonce=current_csp_nonce(request),
                passkey_available=cur.passkey_verifier is not None,
            )
        )
        _set_csrf_cookie(resp, csrf, secure=_is_secure(request, cur))
        return resp

    @app.post("/login", response_model=None)
    async def post_login(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return HTMLResponse(content="Invalid form submission.", status_code=400)
        raw_email = form.get("email", "")
        password = form.get("password", "")
        remember_me = form.get("remember_me") in {"1", "true", "on", "yes"}
        secure = _is_secure(request, cur)
        client_ip = _client_ip(request, cur)

        def _err(msg: str, status_code: int = 401) -> HTMLResponse:
            csrf = _issue_csrf_pair(cipher)
            html = cur.renderer.render_login(
                error=msg,
                email=raw_email,
                csrf_token=csrf,
                csp_nonce=current_csp_nonce(request),
                passkey_available=cur.passkey_verifier is not None,
            )
            resp = HTMLResponse(content=html, status_code=status_code)
            _set_csrf_cookie(resp, csrf, secure=secure)
            return resp

        if not _verify_csrf_token(request, form.get("csrf_token"), cipher):
            return _err("Session expired. Please try again.", status_code=403)

        if not ip_rate_limiter.allow(client_ip):
            return _err("Too many login attempts. Please try again later.", status_code=429)

        try:
            email = normalize_email(raw_email)
        except ValueError:
            await _run_hash_op(hasher.verify, password, "")
            return _err("Invalid email or password.")

        if not account_rate_limiter.allow(f"{client_ip}:{email}"):
            await _run_hash_op(hasher.verify, password, "")
            return _err("Too many login attempts. Please try again later.", status_code=429)

        now = cur.clock.now()
        user = cur.repository.get_auth_user_by_email(email)
        target_hash = user.password_hash if user is not None else ""
        pw_ok = await _run_hash_op(hasher.verify, password, target_hash)

        if user is not None and user.locked_until is not None and user.locked_until > now:
            return _err("Too many failed attempts. Please try again later.", status_code=429)

        if user is None or not user.is_active:
            return _err("Invalid email or password.")

        if not pw_ok:
            new_failures = user.failed_attempts + 1
            locked_until = compute_lockout_until(new_failures, now)
            with cur.repository.transaction():
                cur.repository.record_auth_failure(
                    user.id,
                    failed_attempts=new_failures,
                    locked_until=locked_until,
                    updated_at=now,
                )
            if locked_until is not None:
                return _err("Too many failed attempts. Please try again later.", status_code=429)
            return _err("Invalid email or password.")

        if hasher.needs_rehash(user.password_hash):
            new_pw_hash = await _run_hash_op(hasher.hash, password)
            with cur.repository.transaction():
                user = cur.repository.update_auth_user_credentials(
                    user.id,
                    password_hash=new_pw_hash,
                    updated_at=now,
                )

        if user.totp_enabled and user.totp_secret_enc:
            raw_mfa = generate_opaque_token()
            with cur.repository.transaction():
                cur.repository.create_mfa_challenge(
                    token_hash=hash_token(raw_mfa),
                    user_id=user.id,
                    remember_me=remember_me,
                    expires_at=now + timedelta(minutes=5),
                )
            resp = RedirectResponse(url="/login/totp", status_code=303)
            _, mfa_name, _ = cookie_names(secure)
            resp.set_cookie(
                mfa_name,
                raw_mfa,
                max_age=300,
                httponly=True,
                samesite="lax",
                secure=secure,
                path="/",
            )
            return resp

        return _finalize_login(request, user, remember_me=remember_me)

    @app.post("/login/passkey/options", response_model=None)
    async def post_passkey_login_options(request: Request) -> JSONResponse:
        cur = state["container"]
        if not ip_rate_limiter.allow(_client_ip(request, cur)):
            return JSONResponse(status_code=429, content={"detail": "Too many attempts"})
        if cur.passkey_verifier is None:
            return JSONResponse(status_code=503, content={"detail": "Passkeys are not configured"})
        remember_me = True
        allowed_ids: list[str] | None = None
        raw = await request.body()
        if raw.strip():
            try:
                body = json.loads(raw)
                if isinstance(body, dict):
                    remember_me = bool(body.get("remember_me", True))
                    raw_email = body.get("email")
                    if isinstance(raw_email, str) and raw_email.strip():
                        try:
                            target = cur.repository.get_auth_user_by_email(
                                normalize_email(raw_email)
                            )
                            if target is not None:
                                pks = cur.repository.list_passkeys(target.id)
                                if pks:
                                    allowed_ids = [p.credential_id for p in pks]
                        except ValueError:
                            pass
            except (ValueError, UnicodeEncodeError):
                pass
        rp_id = resolve_webauthn_rp_id(request, cur.config.auth)
        options_json, challenge_b64 = cur.passkey_verifier.generate_authentication_options(
            rp_id=rp_id,
            allowed_credential_ids=allowed_ids,
        )
        raw_cid = generate_opaque_token()
        now = cur.clock.now()
        with cur.repository.transaction():
            cur.repository.create_webauthn_challenge(
                token_hash=hash_token(raw_cid),
                user_id=None,
                purpose="authenticate",
                challenge_b64=challenge_b64,
                remember_me=remember_me,
                expires_at=now + timedelta(minutes=5),
            )
        return JSONResponse(content={"options": json.loads(options_json), "challenge_id": raw_cid})

    @app.post("/login/passkey/verify", response_model=None)
    async def post_passkey_login_verify(request: Request) -> JSONResponse:
        cur = state["container"]
        if not ip_rate_limiter.allow(_client_ip(request, cur)):
            return JSONResponse(status_code=429, content={"detail": "Too many attempts"})
        if cur.passkey_verifier is None:
            return JSONResponse(status_code=503, content={"detail": "Passkeys are not configured"})
        try:
            body = json.loads(await request.body())
        except (ValueError, UnicodeEncodeError):
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
        challenge_id = str(body.get("challenge_id") or "")
        credential = body.get("credential")
        if not challenge_id or credential is None:
            return JSONResponse(
                status_code=400, content={"detail": "challenge_id and credential are required"}
            )
        now = cur.clock.now()
        with cur.repository.transaction():
            ch = cur.repository.pop_webauthn_challenge(
                hash_token(challenge_id), purpose="authenticate", now=now
            )
        if ch is None:
            return JSONResponse(
                status_code=400, content={"detail": "Passkey challenge expired or invalid"}
            )

        if isinstance(credential, dict):
            cred_id = str(credential.get("id") or credential.get("rawId") or "")
            cred_json = json.dumps(credential)
        elif isinstance(credential, str):
            cred_json = credential
            try:
                parsed_cred = json.loads(credential)
                cred_id = str(parsed_cred.get("id") or parsed_cred.get("rawId") or "")
            except ValueError:
                cred_id = ""
        else:
            return JSONResponse(status_code=400, content={"detail": "Invalid credential format"})

        passkey = cur.repository.get_passkey_by_credential_id(cred_id) if cred_id else None
        if passkey is None:
            return JSONResponse(status_code=401, content={"detail": "Unknown passkey"})
        user = cur.repository.get_auth_user_by_id(passkey.user_id)
        if user is None or not user.is_active:
            return JSONResponse(status_code=401, content={"detail": "Account disabled"})

        try:
            verified = cur.passkey_verifier.verify_authentication(
                credential_json=cred_json,
                expected_challenge_b64=ch.challenge_b64,
                expected_rp_id=resolve_webauthn_rp_id(request, cur.config.auth),
                expected_origin=resolve_public_origin(request, cur.config.auth),
                credential_public_key=passkey.public_key,
                credential_current_sign_count=passkey.sign_count,
            )
        except PasskeyError as exc:
            return JSONResponse(status_code=401, content={"detail": str(exc)})

        with cur.repository.transaction():
            cur.repository.update_passkey_usage(
                passkey.id, sign_count=verified.new_sign_count, last_used_at=now
            )
        raw_session, target, secure = _finalize_login_session(
            request, user, remember_me=ch.remember_me
        )
        resp = JSONResponse(content={"ok": True, "redirect_to": target})
        _set_session_cookie(
            resp,
            raw_session,
            remember_me=ch.remember_me,
            session_days=cur.config.auth.session_days,
            secure=secure,
        )
        return resp

    @app.get("/login/totp", response_model=None)
    def get_login_totp(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        raw_mfa = get_cookie_value(request, MFA_COOKIE_NAME, HOST_MFA_COOKIE_NAME)
        if not raw_mfa:
            return RedirectResponse(url="/login", status_code=303)
        csrf = current_csrf_token(request) or _issue_csrf_pair(cipher)
        resp = HTMLResponse(
            content=cur.renderer.render_login_totp(
                csrf_token=csrf, csp_nonce=current_csp_nonce(request)
            )
        )
        _set_csrf_cookie(resp, csrf, secure=_is_secure(request, cur))
        return resp

    @app.post("/login/totp", response_model=None)
    async def post_login_totp(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return HTMLResponse(content="Invalid form submission.", status_code=400)
        secure = _is_secure(request, cur)
        client_ip = _client_ip(request, cur)

        def _err(msg: str, status_code: int = 401) -> HTMLResponse:
            csrf = _issue_csrf_pair(cipher)
            html = cur.renderer.render_login_totp(
                error=msg, csrf_token=csrf, csp_nonce=current_csp_nonce(request)
            )
            resp = HTMLResponse(content=html, status_code=status_code)
            _set_csrf_cookie(resp, csrf, secure=secure)
            return resp

        if not _verify_csrf_token(request, form.get("csrf_token"), cipher):
            return _err("Session expired. Please try again.", status_code=403)

        if not ip_rate_limiter.allow(client_ip):
            return _err("Too many attempts. Please try again later.", status_code=429)

        raw_mfa = get_cookie_value(request, MFA_COOKIE_NAME, HOST_MFA_COOKIE_NAME)
        if not raw_mfa:
            return RedirectResponse(url="/login", status_code=303)

        now = cur.clock.now()
        mfa_hash = hash_token(raw_mfa)
        code = form.get("code", "").strip()
        recovery = form.get("recovery_code", "").strip()

        verified_user: AuthUser | None = None
        verified_remember = False
        err_msg: str | None = None
        err_status = 401
        redirect_login = False

        with cur.repository.transaction():
            challenge = cur.repository.consume_mfa_challenge(mfa_hash, now)
            if challenge is None:
                redirect_login = True
            else:
                attempts = cur.repository.increment_mfa_challenge_attempts(mfa_hash)
                if attempts > 5:
                    cur.repository.delete_mfa_challenge(mfa_hash)
                    err_msg = "Too many failed attempts. Please sign in again."
                    err_status = 429
                else:
                    user = cur.repository.get_auth_user_by_id(challenge.user_id)
                    if user is None or not user.is_active or not user.totp_secret_enc:
                        redirect_login = True
                    elif user.locked_until is not None and user.locked_until > now:
                        err_msg = "Too many failed attempts. Please try again later."
                        err_status = 429
                    elif code:
                        try:
                            secret = cipher.decrypt(
                                user.totp_secret_enc, aad=f"totp:user:{user.id}"
                            )
                        except ValueError:
                            err_msg = "2FA configuration error. Contact an administrator."
                            err_status = 500
                        else:
                            matched_step = verify_totp_code(
                                secret, code, now, last_used_step=user.last_totp_step
                            )
                            if matched_step is not None:
                                cur.repository.record_totp_step(user.id, matched_step, now)
                                cur.repository.delete_mfa_challenge(mfa_hash)
                                verified_user = user
                                verified_remember = challenge.remember_me
                    elif recovery:
                        unused = cur.repository.list_unused_recovery_codes(user.id)
                        matched_code = next(
                            (rc for rc in unused if verify_recovery_code(recovery, rc.code_hash)),
                            None,
                        )
                        if matched_code is not None:
                            cur.repository.mark_recovery_code_used(matched_code.id, now)
                            cur.repository.delete_mfa_challenge(mfa_hash)
                            verified_user = user
                            verified_remember = challenge.remember_me

                    if (
                        not redirect_login
                        and verified_user is None
                        and err_msg is None
                        and user is not None
                    ):
                        new_failures = user.failed_attempts + 1
                        locked_until = compute_lockout_until(new_failures, now)
                        cur.repository.record_auth_failure(
                            user.id,
                            failed_attempts=new_failures,
                            locked_until=locked_until,
                            updated_at=now,
                        )
                        if locked_until is not None:
                            err_msg = "Too many failed attempts. Please try again later."
                            err_status = 429
                        else:
                            err_msg = "Invalid verification code."

        if redirect_login:
            return RedirectResponse(url="/login", status_code=303)
        if verified_user is not None:
            return _finalize_login(request, verified_user, remember_me=verified_remember)
        return _err(err_msg or "Invalid verification code.", status_code=err_status)

    @app.post("/logout", response_model=None)
    def post_logout(request: Request) -> RedirectResponse:
        cur = state["container"]
        raw_cookie = get_cookie_value(request, SESSION_COOKIE_NAME, HOST_SESSION_COOKIE_NAME)
        if raw_cookie:
            with cur.repository.transaction():
                cur.repository.delete_session_by_token_hash(hash_token(raw_cookie))
        resp = RedirectResponse(url="/login", status_code=303)
        _clear_auth_cookies(resp)
        return resp

    @app.get("/invite/{token}", response_model=None)
    def get_invite_accept(token: str, request: Request) -> HTMLResponse:
        cur = state["container"]
        if not ip_rate_limiter.allow(_client_ip(request, cur)):
            return HTMLResponse(content="Too many requests.", status_code=429)
        now = cur.clock.now()
        invite = cur.repository.get_invite_by_token_hash(hash_token(token))
        if invite is None or invite.used_at is not None or invite.expires_at <= now:
            return HTMLResponse(
                content="<h1>Invite Invalid or Expired</h1><p>Ask an admin for a new invite.</p>",
                status_code=404,
            )
        csrf = current_csrf_token(request) or _issue_csrf_pair(cipher)
        html = cur.renderer.render_invite_accept(
            email=invite.email,
            role=invite.role,
            token=token,
            csrf_token=csrf,
            csp_nonce=current_csp_nonce(request),
        )
        resp = HTMLResponse(content=html)
        _set_csrf_cookie(resp, csrf, secure=_is_secure(request, cur))
        return resp

    @app.post("/invite/{token}", response_model=None)
    async def post_invite_accept(token: str, request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        if not ip_rate_limiter.allow(_client_ip(request, cur)):
            return HTMLResponse(content="Too many requests.", status_code=429)
        now = cur.clock.now()
        invite = cur.repository.get_invite_by_token_hash(hash_token(token))
        if invite is None or invite.used_at is not None or invite.expires_at <= now:
            return HTMLResponse(
                content="<h1>Invite Invalid or Expired</h1>",
                status_code=404,
            )
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return HTMLResponse(content="Invalid form submission.", status_code=400)
        secure = _is_secure(request, cur)

        def _err(msg: str, status_code: int = 400) -> HTMLResponse:
            csrf = _issue_csrf_pair(cipher)
            html = cur.renderer.render_invite_accept(
                email=invite.email,
                role=invite.role,
                token=token,
                error=msg,
                csrf_token=csrf,
                csp_nonce=current_csp_nonce(request),
            )
            resp = HTMLResponse(content=html, status_code=status_code)
            _set_csrf_cookie(resp, csrf, secure=secure)
            return resp

        if not _verify_csrf_token(request, form.get("csrf_token"), cipher):
            return _err("Session expired. Please try again.", status_code=403)

        password = form.get("password", "")
        confirm = form.get("password_confirm", "")
        if password != confirm:
            return _err("Passwords do not match.")
        pw_err = validate_password_strength(password)
        if pw_err is not None:
            return _err(pw_err)
        if cur.repository.get_auth_user_by_email(invite.email) is not None:
            return _err("An account with this email already exists.", status_code=409)

        pw_hash = await _run_hash_op(hasher.hash, password)
        with cur.repository.transaction():
            user = cur.repository.create_auth_user(
                email=invite.email,
                password_hash=pw_hash,
                role=invite.role,
                created_at=now,
                display_name=form.get("display_name", ""),
                must_change_password=False,
            )
            cur.repository.mark_invite_used(invite.id, now)
        return _finalize_login(request, user, remember_me=True, redirect_to="/articles")

    # --- Settings -> Security (all authenticated users) ---

    def _render_security_page(
        request: Request,
        *,
        message: str | None = None,
        error: str | None = None,
        recovery_codes: list[str] | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return HTMLResponse(content="Unauthorized", status_code=401)
        fresh_user = cur.repository.get_auth_user_by_id(user.id) or user
        sess = current_session(request)
        from rss_distill.settings_schema import sections_for_role

        html = cur.renderer.render_settings(
            cur.config,
            section="security",
            sections=sections_for_role(fresh_user.role),
            message=message,
            error=error,
            header_status=build_header_status(cur, user_id=fresh_user.id),
            current_user=fresh_user,
            security_ctx=build_security_context(
                cur, fresh_user, sess, cipher, recovery_codes=recovery_codes
            ),
            csrf_token=current_csrf_token(request),
            csp_nonce=current_csp_nonce(request),
        )
        return HTMLResponse(content=html, status_code=status_code)

    @app.post("/settings/security/credentials", response_model=None)
    async def post_security_credentials(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return _render_security_page(request, error="Invalid form submission.", status_code=400)
        cur_pw = form.get("current_password", "")
        if not await _run_hash_op(hasher.verify, cur_pw, user.password_hash):
            return _render_security_page(
                request, error="Current password is incorrect.", status_code=400
            )
        try:
            new_email = normalize_email(form.get("email", user.email))
        except ValueError as exc:
            return _render_security_page(request, error=str(exc), status_code=400)
        existing = cur.repository.get_auth_user_by_email(new_email)
        if existing is not None and existing.id != user.id:
            return _render_security_page(
                request, error="That email is already in use.", status_code=400
            )

        new_pw = form.get("new_password", "")
        if user.must_change_password and (not new_pw or new_pw == cur_pw):
            return _render_security_page(
                request,
                error="You must set a new password different from the temporary password.",
                status_code=400,
            )

        new_hash: str | None = None
        if new_pw:
            pw_err = validate_password_strength(new_pw)
            if pw_err is not None:
                return _render_security_page(request, error=pw_err, status_code=400)
            new_hash = await _run_hash_op(hasher.hash, new_pw)

        now = cur.clock.now()
        sess = current_session(request)
        with cur.repository.transaction():
            updated_user = cur.repository.update_auth_user_credentials(
                user.id,
                email=new_email,
                display_name=form.get("display_name", user.display_name),
                password_hash=new_hash,
                must_change_password=False if new_hash is not None else None,
                updated_at=now,
            )
            if new_hash is not None and sess is not None:
                cur.repository.delete_other_sessions(user.id, sess.id)
        if new_hash is not None:
            remove_bootstrap_credentials_file(cur.config.server.db_path)

        resp = RedirectResponse(
            url=f"/settings?section=security&msg={quote('Credentials updated.')}",
            status_code=303,
        )
        if new_hash is not None:
            _rotate_session(request, resp, cur, updated_user, sess, secure=_is_secure(request, cur))
        return resp

    @app.post("/settings/security/totp/start", response_model=None)
    def post_totp_start(request: Request) -> RedirectResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        if user.totp_enabled:
            return RedirectResponse(url="/settings?section=security", status_code=303)
        secret = generate_totp_secret()
        enc = cipher.encrypt(secret, aad=f"totp:user:{user.id}")
        with cur.repository.transaction():
            cur.repository.update_auth_user_totp(
                user.id,
                totp_secret_enc=enc,
                totp_enabled=False,
                last_totp_step=None,
                updated_at=cur.clock.now(),
            )
        return RedirectResponse(url="/settings?section=security", status_code=303)

    @app.post("/settings/security/totp/confirm", response_model=None)
    async def post_totp_confirm(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        if not user.totp_secret_enc:
            return _render_security_page(request, error="Start 2FA setup first.", status_code=400)
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return _render_security_page(request, error="Invalid form submission.", status_code=400)
        now = cur.clock.now()
        try:
            secret = cipher.decrypt(user.totp_secret_enc, aad=f"totp:user:{user.id}")
        except ValueError:
            return _render_security_page(
                request, error="Failed to decrypt 2FA secret.", status_code=400
            )
        matched_step = verify_totp_code(secret, form.get("code", ""), now)
        if matched_step is None:
            return _render_security_page(
                request, error="Invalid 6-digit code. Try again.", status_code=400
            )
        codes = generate_recovery_codes()
        with cur.repository.transaction():
            cur.repository.update_auth_user_totp(
                user.id,
                totp_secret_enc=user.totp_secret_enc,
                totp_enabled=True,
                last_totp_step=matched_step,
                updated_at=now,
            )
            cur.repository.replace_recovery_codes(user.id, [hash_recovery_code(c) for c in codes])
        resp = _render_security_page(
            request,
            message="Two-factor authentication is now enabled.",
            recovery_codes=codes,
        )
        _rotate_session(
            request, resp, cur, user, current_session(request), secure=_is_secure(request, cur)
        )
        return resp

    @app.post("/settings/security/totp/disable", response_model=None)
    async def post_totp_disable(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return _render_security_page(request, error="Invalid form submission.", status_code=400)
        if not await _run_hash_op(
            hasher.verify, form.get("current_password", ""), user.password_hash
        ):
            return _render_security_page(
                request, error="Current password is incorrect.", status_code=400
            )
        if cur.repository.count_passkeys(user.id) == 0:
            totp_code = form.get("totp_code", "").strip()
            now = cur.clock.now()
            verified_mfa = False
            if totp_code and user.totp_secret_enc:
                try:
                    secret = cipher.decrypt(user.totp_secret_enc, aad=f"totp:user:{user.id}")
                except ValueError:
                    secret = ""
                if (
                    secret
                    and verify_totp_code(secret, totp_code, now, last_used_step=user.last_totp_step)
                    is not None
                ):
                    verified_mfa = True
                if not verified_mfa:
                    unused = cur.repository.list_unused_recovery_codes(user.id)
                    if any(verify_recovery_code(totp_code, rc.code_hash) for rc in unused):
                        verified_mfa = True
            if not verified_mfa:
                return _render_security_page(
                    request,
                    error="Valid 2FA or recovery code is required to disable 2FA.",
                    status_code=400,
                )
        with cur.repository.transaction():
            cur.repository.update_auth_user_totp(
                user.id,
                totp_secret_enc=None,
                totp_enabled=False,
                last_totp_step=None,
                updated_at=cur.clock.now(),
            )
            cur.repository.replace_recovery_codes(user.id, [])
        resp = RedirectResponse(
            url=f"/settings?section=security&msg={quote('2FA disabled.')}",
            status_code=303,
        )
        _rotate_session(
            request, resp, cur, user, current_session(request), secure=_is_secure(request, cur)
        )
        return resp

    @app.post("/settings/security/recovery-codes/regenerate", response_model=None)
    async def post_regenerate_recovery_codes(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return _render_security_page(request, error="Invalid form submission.", status_code=400)
        if not await _run_hash_op(
            hasher.verify, form.get("current_password", ""), user.password_hash
        ):
            return _render_security_page(
                request, error="Current password is incorrect.", status_code=400
            )
        codes = generate_recovery_codes()
        with cur.repository.transaction():
            cur.repository.replace_recovery_codes(user.id, [hash_recovery_code(c) for c in codes])
        return _render_security_page(
            request,
            message="Recovery codes regenerated.",
            recovery_codes=codes,
        )

    @app.post("/settings/security/passkeys/register/options", response_model=None)
    def post_passkey_register_options(request: Request) -> JSONResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        if cur.passkey_verifier is None:
            return JSONResponse(status_code=503, content={"detail": "Passkeys are not configured"})
        existing = cur.repository.list_passkeys(user.id)
        options_json, challenge_b64 = cur.passkey_verifier.generate_registration_options(
            rp_id=resolve_webauthn_rp_id(request, cur.config.auth),
            rp_name=cur.config.auth.webauthn_rp_name,
            user_id=user.id,
            user_email=user.email,
            user_display_name=user.display_name or user.email,
            existing_credential_ids=[p.credential_id for p in existing],
        )
        raw_cid = generate_opaque_token()
        now = cur.clock.now()
        with cur.repository.transaction():
            cur.repository.create_webauthn_challenge(
                token_hash=hash_token(raw_cid),
                user_id=user.id,
                purpose="register",
                challenge_b64=challenge_b64,
                remember_me=False,
                expires_at=now + timedelta(minutes=5),
            )
        return JSONResponse(content={"options": json.loads(options_json), "challenge_id": raw_cid})

    @app.post("/settings/security/passkeys/register/verify", response_model=None)
    async def post_passkey_register_verify(request: Request) -> JSONResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
        if cur.passkey_verifier is None:
            return JSONResponse(status_code=503, content={"detail": "Passkeys are not configured"})
        try:
            body = json.loads(await request.body())
        except (ValueError, UnicodeEncodeError):
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload"})
        challenge_id = str(body.get("challenge_id") or "")
        credential = body.get("credential")
        label = str(body.get("label") or "Passkey").strip()[:64] or "Passkey"
        if not challenge_id or credential is None:
            return JSONResponse(
                status_code=400, content={"detail": "challenge_id and credential are required"}
            )
        now = cur.clock.now()
        with cur.repository.transaction():
            ch = cur.repository.pop_webauthn_challenge(
                hash_token(challenge_id), purpose="register", now=now
            )
        if ch is None or ch.user_id != user.id:
            return JSONResponse(
                status_code=400, content={"detail": "Passkey challenge expired or invalid"}
            )
        cred_json = json.dumps(credential) if isinstance(credential, dict) else str(credential)
        try:
            verified = cur.passkey_verifier.verify_registration(
                credential_json=cred_json,
                expected_challenge_b64=ch.challenge_b64,
                expected_rp_id=resolve_webauthn_rp_id(request, cur.config.auth),
                expected_origin=resolve_public_origin(request, cur.config.auth),
            )
        except PasskeyError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        with cur.repository.transaction():
            pk = cur.repository.create_passkey(
                user_id=user.id,
                credential_id=verified.credential_id,
                public_key=verified.public_key,
                sign_count=verified.sign_count,
                transports=verified.transports,
                aaguid=verified.aaguid,
                label=label,
                created_at=now,
            )
        return JSONResponse(
            content={
                "ok": True,
                "passkey": {
                    "id": pk.id,
                    "label": pk.label,
                    "created_at": pk.created_at.isoformat(),
                },
            }
        )

    @app.post("/settings/security/passkeys/{passkey_id}/delete", response_model=None)
    def post_delete_passkey(passkey_id: int, request: Request) -> RedirectResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        with cur.repository.transaction():
            cur.repository.delete_passkey(passkey_id, user.id)
        resp = RedirectResponse(
            url=f"/settings?section=security&msg={quote('Passkey removed.')}",
            status_code=303,
        )
        _rotate_session(
            request, resp, cur, user, current_session(request), secure=_is_secure(request, cur)
        )
        return resp

    @app.post("/settings/security/sessions/{session_id}/revoke", response_model=None)
    def post_revoke_session(session_id: int, request: Request) -> RedirectResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        with cur.repository.transaction():
            cur.repository.delete_session(session_id, user.id)
        return RedirectResponse(
            url=f"/settings?section=security&msg={quote('Session revoked.')}",
            status_code=303,
        )

    @app.post("/settings/security/sessions/revoke-others", response_model=None)
    def post_revoke_other_sessions(request: Request) -> RedirectResponse:
        cur = state["container"]
        user = current_user(request)
        sess = current_session(request)
        if user is None or sess is None:
            return RedirectResponse(url="/login", status_code=303)
        with cur.repository.transaction():
            count = cur.repository.delete_other_sessions(user.id, sess.id)
        return RedirectResponse(
            url=f"/settings?section=security&msg={quote(f'Signed out {count} other session(s).')}",
            status_code=303,
        )

    # --- Settings -> Users (admin only) ---

    def _render_users_page(
        request: Request,
        *,
        message: str | None = None,
        error: str | None = None,
        new_invite_url: str | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        from rss_distill.settings_schema import sections_for_role

        html = cur.renderer.render_settings(
            cur.config,
            section="users",
            sections=sections_for_role(user.role if user else "admin"),
            message=message,
            error=error,
            header_status=build_header_status(cur, user_id=user.id if user else None),
            current_user=user,
            users_ctx=build_users_context(cur, new_invite_url=new_invite_url),
            csrf_token=current_csrf_token(request),
            csp_nonce=current_csp_nonce(request),
        )
        return HTMLResponse(content=html, status_code=status_code)

    @app.post("/settings/users/invite", response_model=None)
    async def post_create_invite(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        admin = current_user(request)
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return _render_users_page(request, error="Invalid form submission.", status_code=400)
        try:
            email = normalize_email(form.get("email", ""))
        except ValueError as exc:
            return _render_users_page(request, error=str(exc), status_code=400)
        if cur.repository.get_auth_user_by_email(email) is not None:
            return _render_users_page(
                request, error="A user with that email already exists.", status_code=400
            )
        raw_role = form.get("role", "user").strip().lower()
        role: UserRole = "admin" if raw_role == "admin" else "user"
        raw_token = generate_opaque_token()
        now = cur.clock.now()
        with cur.repository.transaction():
            cur.repository.create_invite(
                token_hash=hash_token(raw_token),
                email=email,
                role=role,
                created_by_user_id=admin.id if admin else None,
                created_at=now,
                expires_at=now + timedelta(hours=cur.config.auth.invite_ttl_hours),
            )
        base_url = resolve_public_origin(request, cur.config.auth).rstrip("/")
        invite_url = f"{base_url}/invite/{raw_token}"
        return _render_users_page(
            request,
            message=f"Invite created for {email}.",
            new_invite_url=invite_url,
        )

    @app.post("/settings/users/invites/{invite_id}/revoke", response_model=None)
    def post_revoke_invite(invite_id: int) -> RedirectResponse:
        cur = state["container"]
        with cur.repository.transaction():
            cur.repository.delete_invite(invite_id)
        return RedirectResponse(
            url=f"/settings?section=users&msg={quote('Invite revoked.')}",
            status_code=303,
        )

    @app.post("/settings/users/{target_id}/role", response_model=None)
    async def post_change_user_role(
        target_id: int, request: Request
    ) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        actor = current_user(request)
        if actor is not None and actor.id == target_id:
            return _render_users_page(
                request, error="You cannot change your own role.", status_code=400
            )
        try:
            form = await _read_fields(request)
        except (ValueError, UnicodeEncodeError):
            return _render_users_page(request, error="Invalid form submission.", status_code=400)
        new_role: UserRole = "admin" if form.get("role") == "admin" else "user"
        target = cur.repository.get_auth_user_by_id(target_id)
        if target is None:
            return _render_users_page(request, error="User not found.", status_code=404)
        if target.role == "admin" and new_role == "user":
            active_admins = [
                u for u in cur.repository.list_auth_users() if u.role == "admin" and u.is_active
            ]
            if len(active_admins) <= 1:
                return _render_users_page(
                    request, error="Cannot demote the last active admin.", status_code=400
                )
        with cur.repository.transaction():
            cur.repository.update_auth_user_admin_fields(
                target_id, role=new_role, updated_at=cur.clock.now()
            )
        return RedirectResponse(
            url=f"/settings?section=users&msg={quote('User role updated.')}",
            status_code=303,
        )

    @app.post("/settings/users/{target_id}/toggle-active", response_model=None)
    def post_toggle_user_active(
        target_id: int, request: Request
    ) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        actor = current_user(request)
        if actor is not None and actor.id == target_id:
            return _render_users_page(
                request, error="You cannot disable your own account.", status_code=400
            )
        target = cur.repository.get_auth_user_by_id(target_id)
        if target is None:
            return _render_users_page(request, error="User not found.", status_code=404)
        if target.is_active and target.role == "admin":
            active_admins = [
                u for u in cur.repository.list_auth_users() if u.role == "admin" and u.is_active
            ]
            if len(active_admins) <= 1:
                return _render_users_page(
                    request, error="Cannot disable the last active admin.", status_code=400
                )
        new_active = not target.is_active
        with cur.repository.transaction():
            cur.repository.update_auth_user_admin_fields(
                target_id, is_active=new_active, updated_at=cur.clock.now()
            )
            if not new_active:
                cur.repository.delete_all_sessions(target_id)
        return RedirectResponse(
            url=f"/settings?section=users&msg={quote('User status updated.')}",
            status_code=303,
        )

    @app.post("/settings/users/{target_id}/reset-totp", response_model=None)
    def post_admin_reset_totp(target_id: int) -> RedirectResponse:
        cur = state["container"]
        with cur.repository.transaction():
            cur.repository.update_auth_user_totp(
                target_id,
                totp_secret_enc=None,
                totp_enabled=False,
                last_totp_step=None,
                updated_at=cur.clock.now(),
            )
            cur.repository.replace_recovery_codes(target_id, [])
        return RedirectResponse(
            url=f"/settings?section=users&msg={quote('User 2FA reset.')}",
            status_code=303,
        )

    @app.post("/settings/users/{target_id}/reset-passkeys", response_model=None)
    def post_admin_reset_passkeys(target_id: int) -> RedirectResponse:
        cur = state["container"]
        with cur.repository.transaction():
            cur.repository.delete_all_passkeys(target_id)
        return RedirectResponse(
            url=f"/settings?section=users&msg={quote('User passkeys reset.')}",
            status_code=303,
        )
