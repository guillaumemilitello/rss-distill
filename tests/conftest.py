"""Shared pytest fixtures to isolate tests from local .env secrets."""

import pytest


@pytest.fixture(autouse=True)
def _isolate_from_local_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent local .env from leaking LESS_NEWS_TOKEN or API keys into unit/integration tests."""
    monkeypatch.delenv("LESS_NEWS_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr("less_news.config.load_dotenv", lambda *_a, **_kw: False)
