"""Web authentication middleware, RBAC, TOTP 2FA, invites, and security/user routes."""

import base64
from datetime import timedelta
from typing import Any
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
from rss_distill.ports import PasswordHasher, SecretCipher
from rss_distill.web_forms import parse_form_body
from rss_distill.web_security import (
    CSRF_COOKIE_NAME,
    MFA_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    build_header_status,
    extract_client_ip,
    is_secure_request,
    render_qr_svg,
    verify_same_origin,
)

_PUBLIC_PATHS = frozenset({"/healthz", "/login", "/login/totp"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ADMIN_PATH_PREFIXES = (
    "/diagnostics",
    "/settings/feeds",
    "/settings/groups",
    "/settings/backups",
    "/settings/update",
    "/settings/keywords",
    "/settings/users",
)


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
        return sec != "security"
    return False


def _set_session_cookie(
    resp: Response,
    raw_token: str,
    *,
    remember_me: bool,
    session_days: int,
    secure: bool,
) -> None:
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        raw_token,
        max_age=(session_days * 86400) if remember_me else None,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _issue_csrf_pair(cipher: SecretCipher) -> str:
    return cipher.sign_csrf(generate_opaque_token())


def _set_csrf_cookie(resp: Response, token: str, *, secure: bool) -> None:
    resp.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        max_age=3600,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def _verify_csrf_form(request: Request, form_token: str | None, cipher: SecretCipher) -> bool:
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
    if not form_token or not cookie_token:
        return False
    if form_token != cookie_token:
        return False
    return cipher.verify_csrf(form_token)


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
    return {
        "sessions": container.repository.list_sessions(user.id),
        "current_session_id": session.id if session is not None else None,
        "unused_recovery_count": len(container.repository.list_unused_recovery_codes(user.id)),
        "pending_totp_secret": pending_secret,
        "pending_totp_qr_data_uri": pending_qr_uri,
        "recovery_codes": recovery_codes or [],
    }


def build_users_context(
    container: AppContainer,
    *,
    new_invite_url: str | None = None,
) -> dict[str, Any]:
    """Assemble template context for Settings -> Users (admin only)."""
    now = container.clock.now()
    return {
        "users": container.repository.list_auth_users(),
        "pending_invites": container.repository.list_pending_invites(now),
        "new_invite_url": new_invite_url,
    }


def register_auth(
    app: FastAPI,
    state: dict[str, AppContainer],
    *,
    hasher: PasswordHasher,
    cipher: SecretCipher,
    require_auth: bool,
) -> None:
    """Register security middleware, login/TOTP/invite routes, and Settings Security/Users."""

    async def _read_fields(request: Request) -> dict[str, str]:
        raw_body = await request.body()
        return parse_form_body(request.headers.get("content-type", ""), raw_body).fields

    def _finalize_login(
        request: Request,
        user: AuthUser,
        *,
        remember_me: bool,
        redirect_to: str = "/",
    ) -> RedirectResponse:
        cur = state["container"]
        now = cur.clock.now()
        raw_session = generate_opaque_token()
        ttl = timedelta(days=cur.config.auth.session_days) if remember_me else timedelta(hours=24)
        trust_proxy = cur.config.auth.trust_proxy_headers
        with cur.repository.transaction():
            cur.repository.reset_auth_failures(user.id, now)
            cur.repository.create_session(
                user_id=user.id,
                token_hash=hash_token(raw_session),
                remember_me=remember_me,
                user_agent=request.headers.get("user-agent", ""),
                ip_address=extract_client_ip(request, trust_proxy_headers=trust_proxy),
                created_at=now,
                expires_at=now + ttl,
            )
        target = "/settings?section=security" if user.must_change_password else redirect_to
        resp = RedirectResponse(url=target, status_code=303)
        _set_session_cookie(
            resp,
            raw_session,
            remember_me=remember_me,
            session_days=cur.config.auth.session_days,
            secure=is_secure_request(request, trust_proxy_headers=trust_proxy),
        )
        resp.delete_cookie(MFA_COOKIE_NAME, path="/")
        return resp

    if require_auth:

        @app.middleware("http")
        async def _auth_and_security_middleware(request: Request, call_next: Any) -> Any:
            cur = state["container"]
            trust_proxy = cur.config.auth.trust_proxy_headers
            secure = is_secure_request(request, trust_proxy_headers=trust_proxy)

            if request.method not in _SAFE_METHODS and not verify_same_origin(
                request, trust_proxy_headers=trust_proxy
            ):
                return JSONResponse(status_code=403, content={"detail": "Cross-origin forbidden"})

            path = request.url.path
            renewed_cookie: tuple[str, int] | None = None

            if not _is_public_path(path):
                raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
                now = cur.clock.now()
                session = (
                    cur.repository.get_session_by_token_hash(hash_token(raw_cookie))
                    if raw_cookie
                    else None
                )
                user = (
                    cur.repository.get_auth_user_by_id(session.user_id)
                    if session is not None
                    else None
                )
                if (
                    session is None
                    or session.expires_at <= now
                    or user is None
                    or not user.is_active
                ):
                    if _wants_html(request):
                        return RedirectResponse(url="/login", status_code=303)
                    return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

                request.state.user = user
                request.state.session = session

                threshold = timedelta(minutes=cur.config.auth.session_renewal_threshold_minutes)
                if session.remember_me and (now - session.last_seen_at) >= threshold:
                    new_exp = now + timedelta(days=cur.config.auth.session_days)
                    with cur.repository.transaction():
                        cur.repository.touch_session(
                            session.id, last_seen_at=now, expires_at=new_exp
                        )
                    renewed_cookie = (raw_cookie, cur.config.auth.session_days)

                if user.must_change_password and not (
                    path in {"/logout", "/settings"} or path.startswith("/settings/security")
                ):
                    if _wants_html(request):
                        return RedirectResponse(url="/settings?section=security", status_code=303)
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Password update required before continuing."},
                    )

                if user.role != "admin" and _is_admin_only_request(request):
                    if _wants_html(request):
                        return HTMLResponse(
                            content="<h1>403 Forbidden</h1><p>Admin privileges required.</p>",
                            status_code=403,
                        )
                    return JSONResponse(status_code=403, content={"detail": "Forbidden"})

            response: Response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "same-origin"
            if secure:
                response.headers["Strict-Transport-Security"] = (
                    "max-age=31536000; includeSubDomains"
                )
            if path.startswith(("/login", "/invite", "/settings")):
                response.headers["Cache-Control"] = "no-store"
            if renewed_cookie is not None:
                tok, days = renewed_cookie
                _set_session_cookie(
                    response, tok, remember_me=True, session_days=days, secure=secure
                )
            return response

    @app.get("/login", response_class=HTMLResponse)
    def get_login(request: Request) -> HTMLResponse:
        cur = state["container"]
        csrf = _issue_csrf_pair(cipher)
        resp = HTMLResponse(content=cur.renderer.render_login(csrf_token=csrf))
        _set_csrf_cookie(
            resp,
            csrf,
            secure=is_secure_request(
                request, trust_proxy_headers=cur.config.auth.trust_proxy_headers
            ),
        )
        return resp

    @app.post("/login", response_model=None)
    async def post_login(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        form = await _read_fields(request)
        raw_email = form.get("email", "")
        password = form.get("password", "")
        remember_me = form.get("remember_me") in {"1", "true", "on", "yes"}
        trust_proxy = cur.config.auth.trust_proxy_headers
        secure = is_secure_request(request, trust_proxy_headers=trust_proxy)

        def _err(msg: str, status_code: int = 401) -> HTMLResponse:
            csrf = _issue_csrf_pair(cipher)
            html = cur.renderer.render_login(error=msg, email=raw_email, csrf_token=csrf)
            resp = HTMLResponse(content=html, status_code=status_code)
            _set_csrf_cookie(resp, csrf, secure=secure)
            return resp

        if not _verify_csrf_form(request, form.get("csrf_token"), cipher):
            return _err("Session expired. Please try again.", status_code=403)

        try:
            email = normalize_email(raw_email)
        except ValueError:
            hasher.verify(password, "")
            return _err("Invalid email or password.")

        now = cur.clock.now()
        user = cur.repository.get_auth_user_by_email(email)
        if user is not None and user.locked_until is not None and user.locked_until > now:
            return _err("Too many failed attempts. Please try again later.", status_code=429)

        if user is None or not user.is_active:
            hasher.verify(password, "")
            return _err("Invalid email or password.")

        if not hasher.verify(password, user.password_hash):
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
            with cur.repository.transaction():
                user = cur.repository.update_auth_user_credentials(
                    user.id,
                    password_hash=hasher.hash(password),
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
            resp.set_cookie(
                MFA_COOKIE_NAME,
                raw_mfa,
                max_age=300,
                httponly=True,
                samesite="lax",
                secure=secure,
                path="/",
            )
            return resp

        return _finalize_login(request, user, remember_me=remember_me)

    @app.get("/login/totp", response_model=None)
    def get_login_totp(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        raw_mfa = request.cookies.get(MFA_COOKIE_NAME, "").strip()
        if not raw_mfa:
            return RedirectResponse(url="/login", status_code=303)
        csrf = _issue_csrf_pair(cipher)
        resp = HTMLResponse(content=cur.renderer.render_login_totp(csrf_token=csrf))
        _set_csrf_cookie(
            resp,
            csrf,
            secure=is_secure_request(
                request, trust_proxy_headers=cur.config.auth.trust_proxy_headers
            ),
        )
        return resp

    @app.post("/login/totp", response_model=None)
    async def post_login_totp(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        form = await _read_fields(request)
        trust_proxy = cur.config.auth.trust_proxy_headers
        secure = is_secure_request(request, trust_proxy_headers=trust_proxy)

        def _err(msg: str, status_code: int = 401) -> HTMLResponse:
            csrf = _issue_csrf_pair(cipher)
            html = cur.renderer.render_login_totp(error=msg, csrf_token=csrf)
            resp = HTMLResponse(content=html, status_code=status_code)
            _set_csrf_cookie(resp, csrf, secure=secure)
            return resp

        if not _verify_csrf_form(request, form.get("csrf_token"), cipher):
            return _err("Session expired. Please try again.", status_code=403)

        raw_mfa = request.cookies.get(MFA_COOKIE_NAME, "").strip()
        if not raw_mfa:
            return RedirectResponse(url="/login", status_code=303)

        now = cur.clock.now()
        mfa_hash = hash_token(raw_mfa)
        challenge = cur.repository.consume_mfa_challenge(mfa_hash, now)
        if challenge is None:
            return RedirectResponse(url="/login", status_code=303)

        user = cur.repository.get_auth_user_by_id(challenge.user_id)
        if user is None or not user.is_active or not user.totp_secret_enc:
            return RedirectResponse(url="/login", status_code=303)

        if user.locked_until is not None and user.locked_until > now:
            return _err("Too many failed attempts. Please try again later.", status_code=429)

        code = form.get("code", "").strip()
        recovery = form.get("recovery_code", "").strip()

        if code:
            try:
                secret = cipher.decrypt(user.totp_secret_enc, aad=f"totp:user:{user.id}")
            except ValueError:
                return _err("2FA configuration error. Contact an administrator.", status_code=500)
            matched_step = verify_totp_code(secret, code, now, last_used_step=user.last_totp_step)
            if matched_step is not None:
                with cur.repository.transaction():
                    cur.repository.record_totp_step(user.id, matched_step, now)
                    cur.repository.delete_mfa_challenge(mfa_hash)
                return _finalize_login(request, user, remember_me=challenge.remember_me)
        elif recovery:
            unused = cur.repository.list_unused_recovery_codes(user.id)
            matched_code = next(
                (rc for rc in unused if verify_recovery_code(recovery, rc.code_hash)),
                None,
            )
            if matched_code is not None:
                with cur.repository.transaction():
                    cur.repository.mark_recovery_code_used(matched_code.id, now)
                    cur.repository.delete_mfa_challenge(mfa_hash)
                return _finalize_login(request, user, remember_me=challenge.remember_me)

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
        return _err("Invalid verification code.")

    @app.post("/logout", response_model=None)
    def post_logout(request: Request) -> RedirectResponse:
        cur = state["container"]
        raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        if raw_cookie:
            with cur.repository.transaction():
                cur.repository.delete_session_by_token_hash(hash_token(raw_cookie))
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        resp.delete_cookie(MFA_COOKIE_NAME, path="/")
        return resp

    @app.get("/invite/{token}", response_model=None)
    def get_invite_accept(token: str, request: Request) -> HTMLResponse:
        cur = state["container"]
        now = cur.clock.now()
        invite = cur.repository.get_invite_by_token_hash(hash_token(token))
        if invite is None or invite.used_at is not None or invite.expires_at <= now:
            return HTMLResponse(
                content="<h1>Invite Invalid or Expired</h1><p>Ask an admin for a new invite.</p>",
                status_code=404,
            )
        csrf = _issue_csrf_pair(cipher)
        html = cur.renderer.render_invite_accept(
            email=invite.email,
            role=invite.role,
            token=token,
            csrf_token=csrf,
        )
        resp = HTMLResponse(content=html)
        _set_csrf_cookie(
            resp,
            csrf,
            secure=is_secure_request(
                request, trust_proxy_headers=cur.config.auth.trust_proxy_headers
            ),
        )
        return resp

    @app.post("/invite/{token}", response_model=None)
    async def post_invite_accept(token: str, request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        now = cur.clock.now()
        invite = cur.repository.get_invite_by_token_hash(hash_token(token))
        if invite is None or invite.used_at is not None or invite.expires_at <= now:
            return HTMLResponse(
                content="<h1>Invite Invalid or Expired</h1>",
                status_code=404,
            )
        form = await _read_fields(request)
        trust_proxy = cur.config.auth.trust_proxy_headers
        secure = is_secure_request(request, trust_proxy_headers=trust_proxy)

        def _err(msg: str, status_code: int = 400) -> HTMLResponse:
            csrf = _issue_csrf_pair(cipher)
            html = cur.renderer.render_invite_accept(
                email=invite.email,
                role=invite.role,
                token=token,
                error=msg,
                csrf_token=csrf,
            )
            resp = HTMLResponse(content=html, status_code=status_code)
            _set_csrf_cookie(resp, csrf, secure=secure)
            return resp

        if not _verify_csrf_form(request, form.get("csrf_token"), cipher):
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

        with cur.repository.transaction():
            user = cur.repository.create_auth_user(
                email=invite.email,
                password_hash=hasher.hash(password),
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
        )
        return HTMLResponse(content=html, status_code=status_code)

    @app.post("/settings/security/credentials", response_model=None)
    async def post_security_credentials(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        form = await _read_fields(request)
        if not hasher.verify(form.get("current_password", ""), user.password_hash):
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
        new_hash: str | None = None
        if new_pw:
            pw_err = validate_password_strength(new_pw)
            if pw_err is not None:
                return _render_security_page(request, error=pw_err, status_code=400)
            new_hash = hasher.hash(new_pw)

        now = cur.clock.now()
        sess = current_session(request)
        with cur.repository.transaction():
            cur.repository.update_auth_user_credentials(
                user.id,
                email=new_email,
                display_name=form.get("display_name", user.display_name),
                password_hash=new_hash,
                must_change_password=False,
                updated_at=now,
            )
            if new_hash is not None and sess is not None:
                cur.repository.delete_other_sessions(user.id, sess.id)
        return RedirectResponse(
            url=f"/settings?section=security&msg={quote('Credentials updated.')}",
            status_code=303,
        )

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
        form = await _read_fields(request)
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
        return _render_security_page(
            request,
            message="Two-factor authentication is now enabled.",
            recovery_codes=codes,
        )

    @app.post("/settings/security/totp/disable", response_model=None)
    async def post_totp_disable(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        form = await _read_fields(request)
        if not hasher.verify(form.get("current_password", ""), user.password_hash):
            return _render_security_page(
                request, error="Current password is incorrect.", status_code=400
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
        return RedirectResponse(
            url=f"/settings?section=security&msg={quote('2FA disabled.')}",
            status_code=303,
        )

    @app.post("/settings/security/recovery-codes/regenerate", response_model=None)
    async def post_regenerate_recovery_codes(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        user = current_user(request)
        if user is None:
            return RedirectResponse(url="/login", status_code=303)
        form = await _read_fields(request)
        if not hasher.verify(form.get("current_password", ""), user.password_hash):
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
        )
        return HTMLResponse(content=html, status_code=status_code)

    @app.post("/settings/users/invite", response_model=None)
    async def post_create_invite(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        admin = current_user(request)
        form = await _read_fields(request)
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
        base_url = str(request.base_url).rstrip("/")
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
        form = await _read_fields(request)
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
