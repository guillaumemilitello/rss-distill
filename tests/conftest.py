"""Shared pytest fixtures to isolate tests from local .env secrets."""

import pytest


@pytest.fixture(autouse=True)
def _isolate_from_local_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent local .env from leaking secrets or API keys into unit/integration tests."""
    monkeypatch.delenv("RSS_DISTILL_MASTER_KEY", raising=False)
    monkeypatch.delenv("RSS_DISTILL_ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("RSS_DISTILL_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("RSS_DISTILL__SERVER__DB_PATH", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("rss_distill.config.load_dotenv", lambda *_a, **_kw: False)
