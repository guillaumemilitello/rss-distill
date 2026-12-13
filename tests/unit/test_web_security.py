"""Unit tests for web security helpers, master key validation, and ring-buffer logging."""

import logging

import pytest

from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher, generate_master_key
from rss_distill.logging_config import configure_logging, get_recent_logs, set_log_level
from rss_distill.web_security import is_loopback_host


def test_loopback_and_master_key_validation() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("0.0.0.0") is False  # noqa: S104

    with pytest.raises(RuntimeError, match="RSS_DISTILL_MASTER_KEY"):
        AesGcmSecretCipher("")
    with pytest.raises(RuntimeError, match="32 bytes"):
        AesGcmSecretCipher("c2hvcnQ=")

    cipher = AesGcmSecretCipher(generate_master_key())
    ct = cipher.encrypt("JBSWY3DPEHPK3PXP", aad="totp:user:1")
    assert "JBSWY3DPEHPK3PXP" not in ct
    assert cipher.decrypt(ct, aad="totp:user:1") == "JBSWY3DPEHPK3PXP"

    from rss_distill.web_security import render_qr_svg, render_qr_terminal

    assert "<svg" in render_qr_svg("otpauth://totp/Test:a@b.com?secret=JBSWY3DPEHPK3PXP")
    assert len(render_qr_terminal("otpauth://totp/Test:a@b.com?secret=JBSWY3DPEHPK3PXP")) > 10


def test_ring_buffer_logging_and_live_level_switch() -> None:
    configure_logging("WARNING", file_path=None, ring_buffer_size=50)
    logger = logging.getLogger("rss_distill.test_diag")
    logger.info("should be filtered out")
    logger.warning("sample warning message")
    logs = get_recent_logs(level="WARNING", search="sample warning")
    assert any("sample warning message" in entry.message for entry in logs)

    set_log_level("DEBUG")
    logger.debug("debug after live switch")
    debug_logs = get_recent_logs(level="DEBUG", search="debug after live switch")
    assert len(debug_logs) >= 1
    set_log_level("INFO")


def test_trusted_proxy_and_client_ip_and_origin() -> None:
    from pathlib import Path

    from starlette.requests import Request

    from rss_distill.config import AuthConfig
    from rss_distill.web_security import (
        cookie_names,
        extract_client_ip,
        is_secure_request,
        is_trusted_proxy,
        remove_bootstrap_credentials_file,
        resolve_public_origin,
        resolve_webauthn_rp_id,
        safe_local_redirect,
        verify_same_origin,
        write_bootstrap_credentials_file,
    )

    assert is_trusted_proxy("127.0.0.1", ["127.0.0.1"]) is True
    assert is_trusted_proxy("172.18.0.5", ["172.16.0.0/12"]) is True
    assert is_trusted_proxy("fe80::1%eth0", ["fe80::/10"]) is True
    assert is_trusted_proxy("203.0.113.5", ["127.0.0.1"]) is False
    assert is_trusted_proxy("testclient", ["127.0.0.1"]) is False
    assert is_trusted_proxy(None, ["127.0.0.1"]) is False

    def _make_req(
        headers: dict[str, str] | None = None,
        client_host: str = "127.0.0.1",
        scheme: str = "http",
    ) -> Request:
        raw_headers = [
            (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
        ]
        scope = {
            "type": "http",
            "method": "POST",
            "scheme": scheme,
            "path": "/login",
            "headers": raw_headers,
            "client": (client_host, 12345),
        }
        return Request(scope)

    # Untrusted client cannot spoof x-forwarded-proto or x-forwarded-for
    untrusted_req = _make_req(
        {"x-forwarded-proto": "https", "x-forwarded-for": "1.2.3.4", "host": "app.local"},
        client_host="203.0.113.99",
    )
    assert is_secure_request(untrusted_req, trusted_proxies=["127.0.0.1"]) is False
    assert extract_client_ip(untrusted_req, trusted_proxies=["127.0.0.1"]) == "203.0.113.99"

    # Trusted proxy walks XFF right-to-left past trusted proxies
    trusted_req = _make_req(
        {
            "x-forwarded-proto": "https",
            "x-forwarded-for": "198.51.100.1, 203.0.113.5, 172.18.0.2",
            "x-forwarded-host": "news.example.com",
            "host": "internal:8080",
        },
        client_host="127.0.0.1",
    )
    assert is_secure_request(trusted_req, trusted_proxies=["127.0.0.1", "172.16.0.0/12"]) is True
    assert (
        extract_client_ip(trusted_req, trusted_proxies=["127.0.0.1", "172.16.0.0/12"])
        == "203.0.113.5"
    )

    auth_cfg = AuthConfig(trusted_proxies=["127.0.0.1", "172.16.0.0/12"])
    assert resolve_public_origin(trusted_req, auth_cfg) == "https://news.example.com"
    assert resolve_webauthn_rp_id(trusted_req, auth_cfg) == "news.example.com"

    explicit_cfg = AuthConfig(
        public_origin="https://reader.example.org:8443",
        webauthn_rp_id="example.org",
    )
    assert resolve_public_origin(trusted_req, explicit_cfg) == "https://reader.example.org:8443"
    assert resolve_webauthn_rp_id(trusted_req, explicit_cfg) == "example.org"

    # verify_same_origin
    assert verify_same_origin(_make_req({"origin": "null", "host": "app.local"})) is False
    assert (
        verify_same_origin(_make_req({"sec-fetch-site": "cross-site", "host": "app.local"}))
        is False
    )
    assert (
        verify_same_origin(_make_req({"origin": "https://evil.example", "host": "app.local"}))
        is False
    )
    assert (
        verify_same_origin(_make_req({"origin": "http://app.local", "host": "app.local"})) is True
    )

    # safe_local_redirect
    assert safe_local_redirect("/settings?section=security") == "/settings?section=security"
    assert safe_local_redirect("//evil.com") == "/"
    assert safe_local_redirect("/\\evil.com") == "/"
    assert safe_local_redirect("https://evil.com/x") == "/"
    assert safe_local_redirect("/ok\r\nSet-Cookie: a=b") == "/"
    assert safe_local_redirect(None) == "/"

    # cookie_names
    assert cookie_names(True)[0].startswith("__Host-")
    assert not cookie_names(False)[0].startswith("__Host-")

    # bootstrap credentials file
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "test.db"
        cred = write_bootstrap_credentials_file(str(db), "admin@example.com", "secret-pw")
        assert cred.exists()
        text = cred.read_text(encoding="utf-8")
        assert "admin@example.com" in text
        assert "secret-pw" in text
        remove_bootstrap_credentials_file(str(db))
        assert not cred.exists()


def test_sliding_window_rate_limiter() -> None:
    from rss_distill.web_security import SlidingWindowRateLimiter

    limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=60, max_keys=2)
    assert limiter.allow("ip1", now=100.0) is True
    assert limiter.allow("ip1", now=110.0) is True
    assert limiter.allow("ip1", now=120.0) is True
    assert limiter.allow("ip1", now=130.0) is False
    # After window expires, allowed again
    assert limiter.allow("ip1", now=161.0) is True
    # Bounded capacity evicts oldest key
    assert limiter.allow("ip2", now=162.0) is True
    assert limiter.allow("ip3", now=163.0) is True
