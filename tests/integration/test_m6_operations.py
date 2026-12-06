"""Integration tests for M6 operations: lifespan, catch-up, refresh, healthz, auth, diag."""

import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.fakes import FakeHttpClient, FixedClock, ManualScheduler

from rss_distill.config import AppConfig, FeedConfig, ServerConfig
from rss_distill.container import build_app
from rss_distill.domain import HttpResponse
from rss_distill.ports import HttpError
from rss_distill.web import create_app

_RSS_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0"><channel><title>Tech</title>
  <item>
    <title>Sample Article 1</title>
    <link>https://example.com/sample-1</link>
    <guid>sample-1</guid>
    <description>Body</description>
  </item>
</channel></rss>"""


@pytest.mark.enable_socket
def test_lifespan_recovers_stale_runs_and_triggers_catchup(tmp_path: Path) -> None:
    t0 = datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
    clock = FixedClock(t0)
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "m6.db")),
        reader={"refresh_interval_minutes": 60},
        feeds=[FeedConfig(name="Tech", url="https://example.com/rss.xml", category="Tech")],
    )
    http = FakeHttpClient(
        {
            "https://example.com/rss.xml": HttpResponse(
                status_code=200,
                headers={},
                body=_RSS_SAMPLE,
                final_url="https://example.com/rss.xml",
            )
        }
    )
    container = build_app(
        cfg, overrides={"clock": clock, "http": http, "scheduler": ManualScheduler()}
    )
    stale = container.repository.create_run("schedule", t0 - timedelta(hours=3))

    app = create_app(container, config_path=tmp_path / "config.yaml", close_repo_on_shutdown=False)
    with TestClient(app) as client:
        # Wait briefly for startup catch-up background thread to finish
        for _ in range(40):
            runs = container.repository.list_runs(limit=5)
            if any(r.trigger == "startup" and r.status == "ok" for r in runs):
                break
            time.sleep(0.05)

        health = client.get("/healthz")
        assert health.status_code == 200
        payload = health.json()
        assert payload["status"] == "ok"
        assert payload["db_ok"] is True

        diag = client.get("/diagnostics")
        assert diag.status_code == 200
        assert "Diagnostics" in diag.text
        assert client.get("/diagnostics/logs.txt").status_code == 200

    runs_after = {r.id: r for r in container.repository.list_runs(limit=10)}
    assert runs_after[stale.id].status == "failed"
    assert any(r.trigger == "startup" and r.status == "ok" for r in runs_after.values())


@pytest.mark.enable_socket
def test_concurrent_refresh_runs_once_and_healthz_shows_failing_feeds(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "refresh.db")),
        reader={"refresh_interval_minutes": 0},
        feeds=[FeedConfig(name="Broken", url="https://example.com/broken.xml", category="Tech")],
    )
    http = FakeHttpClient({"https://example.com/broken.xml": HttpError("connection refused")})
    container = build_app(
        cfg, overrides={"clock": FixedClock(), "http": http, "scheduler": ManualScheduler()}
    )
    app = create_app(container, config_path=tmp_path / "config.yaml", close_repo_on_shutdown=False)
    with TestClient(app) as client:
        results: list[int] = []

        def _hit() -> None:
            r = client.post("/refresh", follow_redirects=False)
            results.append(r.status_code)

        t1 = threading.Thread(target=_hit)
        t2 = threading.Thread(target=_hit)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert results == [303, 303]

        for _ in range(40):
            runs = container.repository.list_runs(limit=5)
            if runs and runs[0].status != "running":
                break
            time.sleep(0.05)

        health = client.get("/healthz").json()
        assert health["status"] == "degraded"
        assert len(health["failing_feeds"]) == 1
        assert client.get("/processing").status_code == 404
        articles_page = client.get("/articles").text
        assert "Last run:" not in articles_page
        assert "LLM:" not in articles_page
        assert ">Processing<" not in articles_page
        diag_page = client.get("/diagnostics").text
        assert "connection refused" in diag_page


@pytest.mark.enable_socket
def test_non_loopback_requires_token_and_login_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(
        server=ServerConfig(host="0.0.0.0", db_path=str(tmp_path / "auth.db")),  # noqa: S104
        reader={"refresh_interval_minutes": 0},
    )
    container = build_app(cfg, overrides={"clock": FixedClock(), "scheduler": ManualScheduler()})

    monkeypatch.delenv("RSS_DISTILL_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="RSS_DISTILL_TOKEN"):
        create_app(container, config_path=tmp_path / "config.yaml")

    monkeypatch.setenv("RSS_DISTILL_TOKEN", "test-secret-123")
    app = create_app(container, config_path=tmp_path / "config.yaml", close_repo_on_shutdown=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.post("/refresh", follow_redirects=False).status_code == 401
        redir = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
        assert redir.status_code == 303
        assert redir.headers["location"] == "/login"

        bad_login = client.post("/login", data={"token": "wrong"})
        assert bad_login.status_code == 401

        good_login = client.post(
            "/login", data={"token": "test-secret-123"}, follow_redirects=False
        )
        assert good_login.status_code == 303
        assert client.get("/").status_code == 200


@pytest.mark.enable_socket
def test_settings_backup_restore_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "restore.db")),
        reader={"title": "Original Title", "refresh_interval_minutes": 0},
    )
    container = build_app(cfg, overrides={"clock": FixedClock(), "scheduler": ManualScheduler()})
    app = create_app(container, config_path=cfg_path, close_repo_on_shutdown=False)
    with TestClient(app) as client:
        client.post(
            "/settings/update",
            data={"section": "reader", "title": "Updated Title", "output_language": "en"},
            follow_redirects=False,
        )
        # First save created config.yaml; second save creates a backup of Updated Title
        client.post(
            "/settings/update",
            data={"section": "reader", "title": "Third Title", "output_language": "en"},
            follow_redirects=False,
        )
        backups = sorted((tmp_path / "history").glob("config.*.yaml"))
        assert len(backups) >= 1
        resp = client.post(
            "/settings/backups/restore",
            data={"filename": backups[0].name},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "Updated Title" in client.get("/settings?section=reader").text
