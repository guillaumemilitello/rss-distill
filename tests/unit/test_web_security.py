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
