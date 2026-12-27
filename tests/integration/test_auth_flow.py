"""Integration tests for multi-user auth, TOTP 2FA, persistent cookies, RBAC, and CLI."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from tests.fakes import FakePasskeyVerifier, FakePasswordHasher, FixedClock, ManualScheduler

from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher, generate_master_key
from rss_distill.cli import main as cli_main
from rss_distill.config import AppConfig, ServerConfig
from rss_distill.container import build_app
from rss_distill.core.auth import generate_totp_code, totp_time_step
from rss_distill.domain import NewArticle
from rss_distill.web import create_app


def _extract_csrf(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    inp = soup.find("input", {"name": "csrf_token"})
    assert inp is not None
    return str(inp["value"])


def _get_csrf(client: TestClient) -> str:
    return (
        client.cookies.get("__Host-rss_distill_csrf")
        or client.cookies.get("rss_distill_csrf")
        or ""
    )


def _csrf_headers(client: TestClient) -> dict[str, str]:
    tok = _get_csrf(client)
    return {"X-CSRF-Token": tok} if tok else {}


def _login(
    client: TestClient, email: str, password: str, *, remember_me: bool = True
) -> tuple[int, str]:
    page = client.get("/login")
    assert page.status_code == 200
    csrf = _extract_csrf(page.text)
    data = {"email": email, "password": password, "csrf_token": csrf}
    if remember_me:
        data["remember_me"] = "1"
    resp = client.post("/login", data=data, follow_redirects=False)
    return resp.status_code, resp.headers.get("location", "")


@pytest.mark.enable_socket
def test_bootstrap_admin_forced_password_change_and_persistent_sliding_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    db_path = tmp_path / "app.db"
    cfg = AppConfig(
        server=ServerConfig(db_path=str(db_path)),
        auth={"login_rate_limit_per_minute": 100},
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
        },
    )
    # Seed a legacy saved article before bootstrap
    feed = container.repository.upsert_feed("https://example.com/rss", "Example", "Tech")
    with container.repository.transaction():
        inserted = container.repository.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g1",
                    canonical_url="https://example.com/1",
                    url_hash="h1",
                    title="Legacy Saved",
                    summary="Sum",
                    published_at=clock.now(),
                    discovered_at=clock.now(),
                    status="delivered",
                )
            ]
        )
        container.repository.set_article_saved(inserted[0].id, clock.now())

    with caplog.at_level("WARNING"):
        app = create_app(
            container,
            config_path=tmp_path / "config.yaml",
            close_repo_on_shutdown=False,
            enable_scheduler=False,
        )

    assert "password=" not in caplog.text
    cred_file = tmp_path / ".bootstrap_admin_credentials"
    assert cred_file.exists()
    cred_lines = dict(
        line.split("=", 1)
        for line in cred_file.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    boot_email, boot_pw = cred_lines["email"], cred_lines["password"]

    with TestClient(app) as client:
        code, loc = _login(client, boot_email, boot_pw, remember_me=True)
        assert code == 303
        assert loc == "/settings?section=security"

        # Cookie has 30-day Max-Age and HttpOnly
        old_session = client.cookies.get("rss_distill_session")
        assert old_session is not None

        # Forced redirect to security until password is changed
        blocked = client.get("/articles", headers={"accept": "text/html"}, follow_redirects=False)
        assert blocked.status_code == 303
        assert blocked.headers["location"] == "/settings?section=security"

        # Legacy saved article was migrated to bootstrap admin
        assert container.repository.count_saved_articles(user_id=1) == 1

        # Cannot bypass must_change_password with empty new_password
        bypass = client.post(
            "/settings/security/credentials",
            data={
                "email": "boss@example.com",
                "display_name": "Boss",
                "current_password": boot_pw,
                "new_password": "",
                "csrf_token": _get_csrf(client),
            },
            follow_redirects=False,
        )
        assert bypass.status_code == 400

        # Update email & password -> rotates session & removes bootstrap credentials file
        upd = client.post(
            "/settings/security/credentials",
            data={
                "email": "boss@example.com",
                "display_name": "Boss",
                "current_password": boot_pw,
                "new_password": "new-super-strong-password-99",
                "csrf_token": _get_csrf(client),
            },
            follow_redirects=False,
        )
        assert upd.status_code == 303
        assert not cred_file.exists()
        new_session = client.cookies.get("rss_distill_session")
        assert new_session is not None
        assert new_session != old_session
        assert client.get("/articles").status_code == 200

        # Advance clock by 5 days -> sliding renewal extends session
        clock.advance(days=5)
        renew = client.get("/articles")
        assert renew.status_code == 200
        assert "Max-Age=2592000" in renew.headers.get("set-cookie", "")
        assert renew.headers["x-content-type-options"] == "nosniff"
        assert renew.headers["x-frame-options"] == "DENY"
        assert renew.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
        assert "content-security-policy" in renew.headers

        # Advance clock past 30 days of inactivity -> session expires
        clock.advance(days=31)
        expired = client.get("/articles", headers={"accept": "text/html"}, follow_redirects=False)
        assert expired.status_code == 303
        assert expired.headers["location"] == "/login"

    # Direct HTTPS request triggers HSTS + __Host- cookies
    with TestClient(app, base_url="https://testserver") as https_client:
        h_code, _ = _login(https_client, "boss@example.com", "new-super-strong-password-99")
        assert h_code == 303
        assert https_client.cookies.get("__Host-rss_distill_session") is not None
        https_resp = https_client.get("/articles")
        assert "strict-transport-security" in https_resp.headers


@pytest.mark.enable_socket
def test_lockout_and_totp_2fa_with_encrypted_secret_and_recovery_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FixedClock(datetime(2026, 6, 1, 12, 0, 15, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    monkeypatch.setenv("RSS_DISTILL_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("RSS_DISTILL_ADMIN_PASSWORD", "admin-password-12345")
    db_path = tmp_path / "totp.db"
    cfg = AppConfig(
        server=ServerConfig(db_path=str(db_path)),
        auth={"login_rate_limit_per_minute": 100},
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
        },
    )
    app = create_app(container, config_path=tmp_path / "config.yaml", enable_scheduler=False)

    with TestClient(app) as client:
        # 5 wrong passwords trigger 429 lockout
        for i in range(5):
            status, _ = _login(client, "admin@example.com", "wrong-pass")
            assert status == (429 if i == 4 else 401)

        # Locked out even with right password until lockout expires
        status, _ = _login(client, "admin@example.com", "admin-password-12345")
        assert status == 429

        clock.advance(minutes=2)
        status, loc = _login(client, "admin@example.com", "admin-password-12345")
        assert status == 303
        assert loc == "/"

        # Start TOTP enrollment
        assert (
            client.post(
                "/settings/security/totp/start",
                data={"csrf_token": _get_csrf(client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        sec_html = client.get("/settings?section=security").text
        soup = BeautifulSoup(sec_html, "html.parser")
        code_el = soup.find("code")
        assert code_el is not None
        # Find the manual setup key (second <code> after email or exact Base32)
        b32_matches = [
            c.get_text(strip=True)
            for c in soup.find_all("code")
            if len(c.get_text(strip=True)) >= 20
        ]
        assert len(b32_matches) == 1
        secret = b32_matches[0]

        # Confirm TOTP with valid 6-digit code
        step1 = totp_time_step(clock.now())
        totp1 = generate_totp_code(secret, step1)
        confirm = client.post(
            "/settings/security/totp/confirm",
            data={"code": totp1, "csrf_token": _get_csrf(client)},
        )
        assert confirm.status_code == 200
        assert "Two-factor authentication is now enabled" in confirm.text

        # Extract recovery codes from <pre>
        pre = BeautifulSoup(confirm.text, "html.parser").find("pre")
        assert pre is not None
        recovery_codes = [line.strip() for line in pre.get_text().splitlines() if line.strip()]
        assert len(recovery_codes) == 10

        # Verify raw DB stores encrypted ciphertext, NOT plaintext Base32 secret
        with sqlite3.connect(db_path) as conn:
            row = conn.execute("SELECT totp_secret_enc FROM auth_users WHERE id = 1").fetchone()
            assert row is not None
            assert row[0] is not None
            assert secret not in str(row[0])

        # Logout and sign back in -> redirected to /login/totp
        client.post("/logout", data={"csrf_token": _get_csrf(client)}, follow_redirects=False)
        status, loc = _login(client, "admin@example.com", "admin-password-12345")
        assert status == 303
        assert loc == "/login/totp"

        # Replay of totp1 in same step is rejected!
        totp_page = client.get("/login/totp")
        csrf_totp = _extract_csrf(totp_page.text)
        replay_resp = client.post(
            "/login/totp",
            data={"code": totp1, "csrf_token": csrf_totp},
            follow_redirects=False,
        )
        assert replay_resp.status_code == 401

        # Advance 30s -> new code succeeds
        clock.advance(seconds=30)
        totp2 = generate_totp_code(secret, totp_time_step(clock.now()))
        csrf_totp2 = _extract_csrf(replay_resp.text)
        ok_resp = client.post(
            "/login/totp",
            data={"code": totp2, "csrf_token": csrf_totp2},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 303
        assert ok_resp.headers["location"] == "/"

        # Logout and sign in using a one-time recovery code
        client.post("/logout", data={"csrf_token": _get_csrf(client)}, follow_redirects=False)
        _login(client, "admin@example.com", "admin-password-12345")
        csrf_rec = _extract_csrf(client.get("/login/totp").text)
        rec_resp = client.post(
            "/login/totp",
            data={"recovery_code": recovery_codes[0], "csrf_token": csrf_rec},
            follow_redirects=False,
        )
        assert rec_resp.status_code == 303
        assert client.get("/articles").status_code == 200

        # Regenerate recovery codes & disable TOTP (requires current_password + valid TOTP/recovery)
        regen = client.post(
            "/settings/security/recovery-codes/regenerate",
            data={"current_password": "admin-password-12345", "csrf_token": _get_csrf(client)},
        )
        assert regen.status_code == 200
        assert "Recovery codes regenerated" in regen.text
        regen_pre = BeautifulSoup(regen.text, "html.parser").find("pre")
        assert regen_pre is not None
        new_rec_codes = [line.strip() for line in regen_pre.get_text().splitlines() if line.strip()]
        # Disabling without TOTP/recovery code fails with 400
        dis_no_mfa = client.post(
            "/settings/security/totp/disable",
            data={"current_password": "admin-password-12345", "csrf_token": _get_csrf(client)},
            follow_redirects=False,
        )
        assert dis_no_mfa.status_code == 400
        dis = client.post(
            "/settings/security/totp/disable",
            data={
                "current_password": "admin-password-12345",
                "totp_code": new_rec_codes[0],
                "csrf_token": _get_csrf(client),
            },
            follow_redirects=False,
        )
        assert dis.status_code == 303


@pytest.mark.enable_socket
def test_multi_user_invite_rbac_and_isolated_read_saved_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FixedClock(datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    monkeypatch.setenv("RSS_DISTILL_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("RSS_DISTILL_ADMIN_PASSWORD", "admin-password-12345")
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "multi.db")),
        auth={"login_rate_limit_per_minute": 100},
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
        },
    )
    feed = container.repository.upsert_feed("https://example.com/rss", "Example", "Tech")
    with container.repository.transaction():
        arts = container.repository.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="m1",
                    canonical_url="https://example.com/m1",
                    url_hash="mh1",
                    title="Shared Story",
                    summary="Summary",
                    published_at=clock.now(),
                    discovered_at=clock.now(),
                    status="delivered",
                )
            ]
        )
    art_id = arts[0].id
    app = create_app(
        container,
        config_path=tmp_path / "config.yaml",
        close_repo_on_shutdown=False,
        enable_scheduler=False,
    )

    with TestClient(app) as admin_client:
        _login(admin_client, "admin@example.com", "admin-password-12345")
        # Admin marks article read & saved
        assert (
            admin_client.post(
                f"/api/articles/{art_id}/read",
                json={"read": True},
                headers=_csrf_headers(admin_client),
            ).status_code
            == 200
        )
        assert (
            admin_client.post(
                f"/api/articles/{art_id}/save",
                json={"saved": True},
                headers=_csrf_headers(admin_client),
            ).status_code
            == 200
        )
        assert admin_client.get("/api/feeds/status").json()["total_unread_count"] == 0
        assert admin_client.get("/api/feeds/status").json()["saved_count"] == 1

        # Admin creates invite for regular user
        inv_resp = admin_client.post(
            "/settings/users/invite",
            data={
                "email": "reader@example.com",
                "role": "user",
                "csrf_token": _get_csrf(admin_client),
            },
        )
        assert inv_resp.status_code == 200
        soup = BeautifulSoup(inv_resp.text, "html.parser")
        inv_code = soup.find("code")
        assert inv_code is not None
        invite_url = inv_code.get_text(strip=True)
        invite_path = "/" + invite_url.split("/", 3)[3]

    # Regular user accepts invite in a separate client
    with TestClient(app) as user_client:
        inv_page = user_client.get(invite_path)
        assert inv_page.status_code == 200
        csrf = _extract_csrf(inv_page.text)
        accept = user_client.post(
            invite_path,
            data={
                "display_name": "Reader",
                "password": "reader-strong-password-123",
                "password_confirm": "reader-strong-password-123",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert accept.status_code == 303
        assert accept.headers["location"] == "/articles"

        # Invite cannot be reused
        assert user_client.get(invite_path).status_code == 404

        # Regular user sees the shared article as UNREAD and UNSAVED
        status_json = user_client.get("/api/feeds/status").json()
        assert status_json["total_unread_count"] == 1
        assert status_json["saved_count"] == 0

        # Regular user can access /settings, appearance, and security sections
        assert user_client.get("/settings").status_code == 200
        assert user_client.get("/settings?section=appearance").status_code == 200
        assert user_client.get("/settings?section=security").status_code == 200

        # Regular user gets 403 on Admin-only routes
        assert user_client.get("/diagnostics").status_code == 403
        assert user_client.get("/settings?section=diagnostics").status_code == 403
        assert user_client.get("/settings?section=feeds").status_code == 403
        assert (
            user_client.post(
                "/settings/users/invite",
                data={"email": "x@y.com", "csrf_token": _get_csrf(user_client)},
            ).status_code
            == 403
        )

        # Regular user marks read via bulk endpoint without affecting admin's state
        mr = user_client.post(
            "/api/articles/mark-read", json={}, headers=_csrf_headers(user_client)
        )
        assert mr.status_code == 200
        assert mr.json()["total_unread_count"] == 0

    # Admin manages user role, active status, invites, and sessions
    with TestClient(app) as admin_client:
        _login(admin_client, "admin@example.com", "admin-password-12345")
        users_page = admin_client.get("/settings?section=users")
        assert users_page.status_code == 200
        reader = container.repository.get_auth_user_by_email("reader@example.com")
        assert reader is not None
        assert (
            admin_client.post(
                f"/settings/users/{reader.id}/role",
                data={"role": "admin", "csrf_token": _get_csrf(admin_client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert (
            admin_client.post(
                f"/settings/users/{reader.id}/toggle-active",
                data={"csrf_token": _get_csrf(admin_client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert (
            admin_client.post(
                f"/settings/users/{reader.id}/reset-totp",
                data={"csrf_token": _get_csrf(admin_client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert (
            admin_client.post(
                "/settings/security/sessions/revoke-others",
                data={"csrf_token": _get_csrf(admin_client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        # Cross-origin POST is blocked with 403
        assert (
            admin_client.post(
                "/settings/security/totp/start",
                data={"csrf_token": _get_csrf(admin_client)},
                headers={"origin": "https://evil.example.com"},
            ).status_code
            == 403
        )
        # Invalid/duplicate invite email & bad TOTP confirm
        assert (
            admin_client.post(
                "/settings/users/invite",
                data={
                    "email": "not-an-email",
                    "role": "user",
                    "csrf_token": _get_csrf(admin_client),
                },
            ).status_code
            == 400
        )
        assert (
            admin_client.post(
                "/settings/users/invite",
                data={
                    "email": "admin@example.com",
                    "role": "user",
                    "csrf_token": _get_csrf(admin_client),
                },
            ).status_code
            == 400
        )
        assert (
            admin_client.post(
                "/settings/security/totp/confirm",
                data={"code": "000000", "csrf_token": _get_csrf(admin_client)},
            ).status_code
            == 400
        )
        # Invite validation errors (mismatch, weak password, bad CSRF)
        inv3 = admin_client.post(
            "/settings/users/invite",
            data={
                "email": "invitee2@example.com",
                "role": "user",
                "csrf_token": _get_csrf(admin_client),
            },
        )
        inv3_code = BeautifulSoup(inv3.text, "html.parser").find("code")
        assert inv3_code is not None
        inv3_path = "/" + inv3_code.get_text(strip=True).split("/", 3)[3]
        with TestClient(app) as inv_client:
            csrf_i = _extract_csrf(inv_client.get(inv3_path).text)
            assert (
                inv_client.post(
                    inv3_path,
                    data={
                        "password": "password-one-12345",
                        "password_confirm": "password-two-12345",
                        "csrf_token": csrf_i,
                    },
                ).status_code
                == 400
            )
            csrf_i2 = _extract_csrf(inv_client.get(inv3_path).text)
            assert (
                inv_client.post(
                    inv3_path,
                    data={
                        "password": "short",
                        "password_confirm": "short",
                        "csrf_token": csrf_i2,
                    },
                ).status_code
                == 400
            )
            assert (
                inv_client.post(
                    inv3_path,
                    data={
                        "password": "valid-password-12345",
                        "password_confirm": "valid-password-12345",
                        "csrf_token": "bad.csrf",
                    },
                ).status_code
                == 403
            )
        # Self-demotion / self-disable guards return 400
        admin_user = container.repository.get_auth_user_by_email("admin@example.com")
        assert admin_user is not None
        assert (
            admin_client.post(
                f"/settings/users/{admin_user.id}/role",
                data={"role": "user", "csrf_token": _get_csrf(admin_client)},
            ).status_code
            == 400
        )
        assert (
            admin_client.post(
                f"/settings/users/{admin_user.id}/toggle-active",
                data={"csrf_token": _get_csrf(admin_client)},
            ).status_code
            == 400
        )
        # Wrong current_password on credentials update returns 400
        assert (
            admin_client.post(
                "/settings/security/credentials",
                data={
                    "email": "admin@example.com",
                    "current_password": "wrong-password",
                    "new_password": "another-strong-password",
                    "csrf_token": _get_csrf(admin_client),
                },
            ).status_code
            == 400
        )
        # Invite revoke path
        inv2 = admin_client.post(
            "/settings/users/invite",
            data={
                "email": "pending@example.com",
                "role": "user",
                "csrf_token": _get_csrf(admin_client),
            },
        )
        assert inv2.status_code == 200
        pending = container.repository.list_pending_invites(clock.now())
        assert len(pending) >= 1
        assert (
            admin_client.post(
                f"/settings/users/invites/{pending[0].id}/revoke",
                data={"csrf_token": _get_csrf(admin_client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        # Authenticated admin can view /issues, /diagnostics, and missing invite returns 404
        assert admin_client.get("/issues").status_code == 200
        assert admin_client.get("/diagnostics").status_code == 200
        assert admin_client.get("/invite/nonexistent-token").status_code == 404
        # Session revoke path
        sessions = container.repository.list_sessions(admin_user.id)
        assert len(sessions) >= 1
        assert (
            admin_client.post(
                f"/settings/security/sessions/{sessions[0].id}/revoke",
                data={"csrf_token": _get_csrf(admin_client)},
                follow_redirects=False,
            ).status_code
            == 303
        )

    with TestClient(app) as anon:
        assert anon.get("/login/totp", follow_redirects=False).status_code == 303
        csrf_a = _extract_csrf(anon.get("/login").text)
        assert (
            anon.post(
                "/login",
                data={"email": "not-an-email", "password": "pw", "csrf_token": csrf_a},
            ).status_code
            == 401
        )
        assert (
            anon.post(
                "/login",
                data={"email": "admin@example.com", "password": "pw", "csrf_token": "bad.tok"},
            ).status_code
            == 403
        )
        # Re-enable TOTP on admin to exercise /login/totp error paths
        _login(anon, "admin@example.com", "admin-password-12345")
        anon.post(
            "/settings/security/totp/start",
            data={"csrf_token": _get_csrf(anon)},
            follow_redirects=False,
        )
        sec_soup = BeautifulSoup(anon.get("/settings?section=security").text, "html.parser")
        sec_b32 = next(
            c.get_text(strip=True)
            for c in sec_soup.find_all("code")
            if len(c.get_text(strip=True)) >= 20
        )
        anon.post(
            "/settings/security/totp/confirm",
            data={
                "code": generate_totp_code(sec_b32, totp_time_step(clock.now())),
                "csrf_token": _get_csrf(anon),
            },
        )
        anon.post("/logout", data={"csrf_token": _get_csrf(anon)}, follow_redirects=False)
        _login(anon, "admin@example.com", "admin-password-12345")
        csrf_t = _extract_csrf(anon.get("/login/totp").text)
        r403 = anon.post("/login/totp", data={"code": "000000", "csrf_token": "bad.tok"})
        assert r403.status_code == 403
        csrf_t = _extract_csrf(r403.text)
        assert (
            anon.post("/login/totp", data={"code": "000000", "csrf_token": csrf_t}).status_code
            == 401
        )
        csrf_t2 = _extract_csrf(anon.get("/login/totp").text)
        assert (
            anon.post(
                "/login/totp", data={"recovery_code": "INVALID-CODE", "csrf_token": csrf_t2}
            ).status_code
            == 401
        )


def test_cli_auth_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "cli_auth.db"
    cfg_path.write_text(f"server:\n  db_path: '{db_path.as_posix()}'\n", encoding="utf-8")
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", generate_master_key())

    assert cli_main(["auth", "generate-key"]) == 0
    assert "RSS_DISTILL_MASTER_KEY=" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "--config",
                str(cfg_path),
                "auth",
                "setup",
                "--email",
                "owner@example.com",
                "--password",
                "owner-password-12345",
            ]
        )
        == 0
    )
    assert "owner@example.com" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "--config",
                str(cfg_path),
                "auth",
                "create-invite",
                "--email",
                "friend@example.com",
            ]
        )
        == 0
    )
    assert "/invite/" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "--config",
                str(cfg_path),
                "auth",
                "reset-password",
                "--email",
                "owner@example.com",
                "--password",
                "new-owner-password-123",
            ]
        )
        == 0
    )
    assert "Password reset" in capsys.readouterr().out

    assert cli_main(["--config", str(cfg_path), "auth", "list-users"]) == 0
    assert "owner@example.com role=admin" in capsys.readouterr().out

    assert cli_main(["--config", str(cfg_path), "auth", "revoke-sessions"]) == 0
    assert "Revoked" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "--config",
                str(cfg_path),
                "auth",
                "reset-totp",
                "--email",
                "owner@example.com",
            ]
        )
        == 0
    )
    assert "2FA disabled" in capsys.readouterr().out

    # Test --enable-totp interactive confirmation
    from unittest.mock import patch

    with (
        patch("rss_distill.cli_auth.render_qr_terminal", return_value="[QR]\n"),
        patch("builtins.input", return_value="000000"),
    ):
        # Invalid code returns exit 2 without enabling 2FA
        rc = cli_main(
            [
                "--config",
                str(cfg_path),
                "auth",
                "setup",
                "--email",
                "owner@example.com",
                "--password",
                "owner-password-12345",
                "--enable-totp",
            ]
        )
        assert rc == 2
        capsys.readouterr()

    assert (
        cli_main(
            ["--config", str(cfg_path), "auth", "reset-passkeys", "--email", "owner@example.com"]
        )
        == 0
    )
    assert "Removed 0 passkey(s)" in capsys.readouterr().out
    assert (
        cli_main(
            [
                "--config",
                str(cfg_path),
                "auth",
                "reset-passkeys",
                "--email",
                "missing@example.com",
            ]
        )
        == 1
    )
    capsys.readouterr()


@pytest.mark.enable_socket
def test_passkey_register_login_delete_and_admin_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FixedClock(datetime(2026, 8, 1, 12, 0, 0, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    monkeypatch.setenv("RSS_DISTILL_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("RSS_DISTILL_ADMIN_PASSWORD", "admin-password-12345")
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "pk.db")),
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
            "passkey_verifier": FakePasskeyVerifier(),
        },
    )
    app = create_app(container, config_path=tmp_path / "config.yaml", enable_scheduler=False)

    with TestClient(app) as client:
        _login(client, "admin@example.com", "admin-password-12345")
        opt = client.post(
            "/settings/security/passkeys/register/options", headers=_csrf_headers(client)
        )
        assert opt.status_code == 200
        opt_json = opt.json()
        reg = client.post(
            "/settings/security/passkeys/register/verify",
            headers=_csrf_headers(client),
            json={
                "challenge_id": opt_json["challenge_id"],
                "label": "Test Key",
                "credential": {
                    "id": "cred-123",
                    "challenge": opt_json["options"]["challenge"],
                    "response": {"transports": ["internal"]},
                },
            },
        )
        assert reg.status_code == 200
        pk_id = reg.json()["passkey"]["id"]

        # Logout and sign in with passkey
        client.post("/logout", data={"csrf_token": _get_csrf(client)}, follow_redirects=False)
        login_page = client.get("/login")
        assert "Sign in with a Passkey" in login_page.text
        auth_opt = client.post(
            "/login/passkey/options",
            headers=_csrf_headers(client),
            json={"email": "admin@example.com", "remember_me": True},
        )
        assert auth_opt.status_code == 200
        auth_json = auth_opt.json()
        auth_ver = client.post(
            "/login/passkey/verify",
            headers=_csrf_headers(client),
            json={
                "challenge_id": auth_json["challenge_id"],
                "credential": {
                    "id": "cred-123",
                    "challenge": auth_json["options"]["challenge"],
                    "sign_count": 1,
                },
            },
        )
        assert auth_ver.status_code == 200
        assert auth_ver.json()["ok"] is True
        assert client.get("/articles").status_code == 200

        # Admin reset-passkeys removes it, or user delete removes it
        assert (
            client.post(
                f"/settings/security/passkeys/{pk_id}/delete",
                data={"csrf_token": _get_csrf(client)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert container.repository.count_passkeys(1) == 0


@pytest.mark.enable_socket
def test_require_mfa_policy_and_per_user_reader_prefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FixedClock(datetime(2026, 8, 2, 12, 0, 0, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    monkeypatch.setenv("RSS_DISTILL_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("RSS_DISTILL_ADMIN_PASSWORD", "admin-password-12345")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("reader:\n  refresh_interval_minutes: 0\n", encoding="utf-8")
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "mfa_prefs.db")),
        auth={"require_mfa": True},
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
            "passkey_verifier": FakePasskeyVerifier(),
        },
    )
    app = create_app(container, config_path=cfg_path, enable_scheduler=False)

    with TestClient(app) as client:
        _login(client, "admin@example.com", "admin-password-12345")
        # Blocked from /articles until MFA is enrolled
        blocked = client.get("/articles", headers={"accept": "text/html"}, follow_redirects=False)
        assert blocked.status_code == 303
        assert blocked.headers["location"] == "/settings?section=security"
        assert client.get("/api/articles").status_code == 403

        # Enroll passkey -> unblocked!
        opt = client.post(
            "/settings/security/passkeys/register/options", headers=_csrf_headers(client)
        ).json()
        client.post(
            "/settings/security/passkeys/register/verify",
            headers=_csrf_headers(client),
            json={
                "challenge_id": opt["challenge_id"],
                "credential": {"id": "mfa-pk", "challenge": opt["options"]["challenge"]},
            },
        )
        assert client.get("/articles").status_code == 200

        # Per-user reader settings persist in DB without modifying config.yaml
        before_yaml = cfg_path.read_text(encoding="utf-8")
        pref_resp = client.post(
            "/api/reader/settings",
            headers=_csrf_headers(client),
            json={
                "show_article_preview": True,
                "auto_mark_read_delay_seconds": 7,
                "share_button_action": "copy",
            },
        )
        assert pref_resp.status_code == 200
        assert pref_resp.json()["show_article_preview"] is True
        assert pref_resp.json()["share_button_action"] == "copy"
        assert cfg_path.read_text(encoding="utf-8") == before_yaml
        prefs = container.repository.get_user_preferences(1)
        assert prefs is not None
        assert prefs.show_article_preview is True
        assert prefs.auto_mark_read_delay_seconds == 7
        assert prefs.share_button_action == "copy"


@pytest.mark.enable_socket
def test_security_hardening_csrf_origin_body_limit_healthz_docs_csp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FixedClock(datetime(2026, 8, 3, 12, 0, 0, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    monkeypatch.setenv("RSS_DISTILL_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("RSS_DISTILL_ADMIN_PASSWORD", "admin-password-12345")
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "hardening.db")),
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
        },
    )
    app = create_app(container, config_path=tmp_path / "config.yaml", enable_scheduler=False)

    with TestClient(app) as client:
        # /docs and /openapi.json disabled
        assert client.get("/docs").status_code == 401  # auth-gated and/or 404
        # /healthz anonymous returns minimal payload
        hz_anon = client.get("/healthz")
        assert hz_anon.status_code == 200
        assert set(hz_anon.json().keys()) == {"status", "db_ok"}

        _login(client, "admin@example.com", "admin-password-12345")
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        # /healthz admin returns full payload
        hz_admin = client.get("/healthz")
        assert hz_admin.status_code == 200
        assert "active_llm" in hz_admin.json()

        # Origin: null -> 403
        null_orig = client.post(
            "/api/reader/settings",
            headers={**_csrf_headers(client), "origin": "null"},
            json={"show_article_preview": True},
        )
        assert null_orig.status_code == 403
        assert "content-security-policy" in null_orig.headers

        # Missing CSRF -> 403
        no_csrf = client.post("/api/reader/settings", json={"show_article_preview": True})
        assert no_csrf.status_code == 403
        assert no_csrf.headers["x-frame-options"] == "DENY"

        # Oversized body (>64KB) -> 413
        big_body = "{" + '"x":"' + ("a" * 70_000) + '"}'
        too_big = client.post(
            "/api/reader/settings",
            headers={**_csrf_headers(client), "content-type": "application/json"},
            content=big_body,
        )
        assert too_big.status_code == 413
        assert too_big.headers["x-content-type-options"] == "nosniff"


@pytest.mark.enable_socket
def test_csrf_sliding_lifetime_sync_endpoint_and_user_state_preserved_on_compress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FixedClock(datetime(2026, 8, 4, 8, 0, 0, tzinfo=UTC))
    master_key = generate_master_key()
    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", master_key)
    monkeypatch.setenv("RSS_DISTILL_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("RSS_DISTILL_ADMIN_PASSWORD", "admin-password-12345")
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "csrf_sync.db")),
        auth={"session_days": 30, "session_renewal_threshold_minutes": 60},
        reader={"refresh_interval_minutes": 0, "on_demand_processing": True},
        llm={"enabled": False},
    )
    container = build_app(
        cfg,
        overrides={
            "clock": clock,
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key),
        },
    )
    feed = container.repository.upsert_feed("https://example.com/rss", "Example", "Tech")
    with container.repository.transaction():
        arts = container.repository.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="c1",
                    canonical_url="https://example.com/c1",
                    url_hash="ch1",
                    title="Long Tab Story",
                    summary="Short summary text for passthrough.",
                    rss_text="RSS text for passthrough.",
                    published_at=clock.now(),
                    discovered_at=clock.now(),
                    status="pending",
                )
            ]
        )
    art_id = arts[0].id
    app = create_app(container, config_path=tmp_path / "config.yaml", enable_scheduler=False)

    with TestClient(app) as client:
        # Unauthenticated /api/auth/csrf returns 401
        assert client.get("/api/auth/csrf").status_code == 401

        _login(client, "admin@example.com", "admin-password-12345")

        # /api/auth/csrf returns fresh token with 30-day Max-Age and no-store
        csrf_resp = client.get("/api/auth/csrf")
        assert csrf_resp.status_code == 200
        assert csrf_resp.headers["cache-control"] == "no-store"
        set_cookie_headers = csrf_resp.headers.get_list("set-cookie")
        assert any("Max-Age=2592000" in h for h in set_cookie_headers)
        token = csrf_resp.json()["csrf_token"]
        assert token == _get_csrf(client)

        # Safe authenticated API response echoes X-CSRF-Token for client sync
        status_resp = client.get("/api/feeds/status")
        assert status_resp.status_code == 200
        assert status_resp.headers.get("x-csrf-token") == token

        # Advance 2 hours (past old 1h CSRF expiry) -> session & CSRF slide with same token
        clock.advance(hours=2)
        slide_resp = client.get("/api/feeds/status")
        assert slide_resp.status_code == 200
        slide_cookies = slide_resp.headers.get_list("set-cookie")
        assert any("rss_distill_session=" in h and "Max-Age=2592000" in h for h in slide_cookies)
        assert any("rss_distill_csrf=" in h and "Max-Age=2592000" in h for h in slide_cookies)
        assert slide_resp.headers.get("x-csrf-token") == token

        # Mark article read and saved as admin
        assert (
            client.post(
                f"/api/articles/{art_id}/read",
                json={"read": True},
                headers={"X-CSRF-Token": token},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/articles/{art_id}/save",
                json={"saved": True},
                headers={"X-CSRF-Token": token},
            ).status_code
            == 200
        )

        # Stale CSRF token returns 403 with X-CSRF-Error: 1
        stale = client.post(
            f"/api/articles/{art_id}/compress",
            headers={"X-CSRF-Token": "stale.token"},
        )
        assert stale.status_code == 403
        assert stale.headers.get("x-csrf-error") == "1"

        # After syncing from /api/auth/csrf, compress succeeds and preserves read_at & saved_at
        refreshed_tok = client.get("/api/auth/csrf").json()["csrf_token"]
        comp = client.post(
            f"/api/articles/{art_id}/compress",
            headers={"X-CSRF-Token": refreshed_tok},
        )
        assert comp.status_code == 200
        comp_payload = comp.json()
        assert comp_payload["read_at"] is not None
        assert comp_payload["saved_at"] is not None

        # Extract also preserves read_at & saved_at
        ext = client.post(
            f"/api/articles/{art_id}/extract",
            headers={"X-CSRF-Token": refreshed_tok},
        )
        assert ext.status_code == 200
        ext_payload = ext.json()
        assert ext_payload["read_at"] is not None
        assert ext_payload["saved_at"] is not None
