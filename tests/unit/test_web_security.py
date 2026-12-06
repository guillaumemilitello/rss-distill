"""Unit tests for web security helpers and ring-buffer diagnostics logging."""

import logging

import pytest

from rss_distill.logging_config import configure_logging, get_recent_logs, set_log_level
from rss_distill.web_security import is_loopback_host, tokens_match, validate_server_security


def test_loopback_and_token_validation() -> None:
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("0.0.0.0") is False  # noqa: S104

    assert validate_server_security("127.0.0.1", "") is None
    with pytest.raises(RuntimeError, match="RSS_DISTILL_TOKEN"):
        validate_server_security("0.0.0.0", "")  # noqa: S104
    assert validate_server_security("0.0.0.0", "secret-token") == "secret-token"  # noqa: S104
    assert tokens_match("secret-token", "secret-token") is True
    assert tokens_match("wrong", "secret-token") is False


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
