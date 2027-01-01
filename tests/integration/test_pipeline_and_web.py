"""Integration tests for pipeline.run_once and FastAPI web UI."""

from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from tests.fakes import FakeHttpClient, FixedClock, ManualScheduler

from rss_distill.config import AppConfig, FeedConfig, ServerConfig, load_config
from rss_distill.container import build_app
from rss_distill.domain import HttpResponse
from rss_distill.pipeline import run_once
from rss_distill.ports import HttpError
from rss_distill.web import create_app

_RSS_GOOD = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
<channel>
  <title>Tech Feed</title>
  <item>
    <title>New &lt;script&gt;alert(1)&lt;/script&gt; Release</title>
    <link>https://example.com/post-1?utm_source=rss</link>
    <guid>g-1</guid>
    <description>Summary of post 1</description>
  </item>
</channel>
</rss>"""


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_pipeline_and_web_end_to_end(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "app.db")),
        reader={"on_demand_processing": False},
        feeds=[
            FeedConfig(name="Good", url="https://example.com/good.xml", category="Tech"),
            FeedConfig(name="Bad", url="https://example.com/bad.xml", category="Tech"),
        ],
    )
    http = FakeHttpClient(
        {
            "https://example.com/good.xml": HttpResponse(
                status_code=200,
                headers={"etag": '"e1"'},
                body=_RSS_GOOD,
                final_url="https://example.com/good.xml",
            ),
            "https://example.com/bad.xml": HttpError("connection refused"),
        }
    )
    container = build_app(
        cfg,
        overrides={
            "clock": FixedClock(),
            "http": http,
            "scheduler": ManualScheduler(),
        },
    )

    # Run 1 fetches, extracts, and distills articles even though one feed failed
    res1 = run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        distiller=container.distiller,
        repo=container.repository,
        provider_resolver=container.distill_provider_resolver,
        trigger="cli",
    )
    assert res1 is not None
    run1, issue1 = res1
    assert run1.status == "partial"
    assert run1.feeds_ok == 1
    assert run1.feeds_failed == 1
    assert issue1 is None

    articles = container.repository.list_articles_in_range()
    assert len(articles) == 1
    art = articles[0]
    assert art.uuid != ""
    assert art.distilled_text is not None

    # Run 2 on the same fixtures inserts 0 new articles
    res2 = run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        distiller=container.distiller,
        repo=container.repository,
        provider_resolver=container.distill_provider_resolver,
        trigger="cli",
    )
    assert res2 is not None
    run2, _issue2 = res2
    assert run2.new_articles == 0

    # Web UI routes: Reading (/), Articles (/articles), and lazy-loading APIs
    client = TestClient(
        create_app(container, config_path=tmp_path / "config.yaml", require_auth=False)
    )
    root_resp = client.get("/", follow_redirects=False)
    assert root_resp.status_code == 303
    assert root_resp.headers["location"] == "/articles"
    api_resp = client.get("/api/articles")
    assert api_resp.status_code == 200
    assert api_resp.json()["articles"][0]["uuid"] == art.uuid

    articles_resp = client.get("/articles")
    assert articles_resp.status_code == 200
    assert "All Articles" in articles_resp.text
    assert "Good" in articles_resp.text

    for preset in ("today", "24h", "7d", "all"):
        assert client.get(f"/articles?preset={preset}").status_code == 200
    assert (
        client.get("/articles?from_ts=2026-01-01T00:00&to_ts=2026-12-31T23:59").status_code == 200
    )

    api_list = client.get(f"/api/articles?feed_id={art.feed_id}&limit=1&offset=0")
    assert api_list.status_code == 200
    assert len(api_list.json()["articles"]) == 1
    assert api_list.json()["has_more"] is False

    api_detail = client.get(f"/api/articles/{art.id}")
    assert api_detail.status_code == 200
    assert api_detail.json()["uuid"] == art.uuid
    assert api_detail.json()["distilled_text"] == art.distilled_text
    assert client.get("/api/articles/999999").status_code == 404
    assert client.get(f"/api/articles/{art.id}/image").status_code == 404

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    container.repository.save_article_image(
        art.id,
        source_url="https://example.com/art.png",
        content_type="image/png",
        data=png_bytes,
    )
    img_resp = client.get(f"/api/articles/{art.id}/image")
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"] == "image/png"
    assert img_resp.headers["x-content-type-options"] == "nosniff"
    assert img_resp.content == png_bytes

    assert client.get("/processing").status_code == 404

    soup = BeautifulSoup(articles_resp.text, "html.parser")
    assert soup.find("h1") is not None


def test_pipeline_downloads_and_stores_article_image(tmp_path: Path) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    rss = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel>
    <title>Img Feed</title>
    <item>
      <title>Img Story</title>
      <link>https://example.com/img-story</link>
      <guid>img-1</guid>
      <media:content url="https://example.com/hero.png" medium="image" />
      <description>Short summary</description>
    </item>
  </channel>
</rss>"""
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "img.db")),
        reader={"min_words": 1, "on_demand_processing": False},
        feeds=[FeedConfig(name="ImgFeed", url="https://example.com/img.xml", category="Tech")],
    )
    http = FakeHttpClient(
        {
            "https://example.com/img.xml": HttpResponse(
                status_code=200, headers={}, body=rss, final_url="https://example.com/img.xml"
            ),
            "https://example.com/img-story": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=b"<html><body><article><p>Enough words here.</p></article></body></html>",
                final_url="https://example.com/img-story",
            ),
            "https://example.com/hero.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=png_bytes,
                final_url="https://example.com/hero.png",
            ),
        }
    )
    container = build_app(
        cfg, overrides={"clock": FixedClock(), "http": http, "scheduler": ManualScheduler()}
    )
    run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        distiller=container.distiller,
        repo=container.repository,
        trigger="cli",
    )
    articles = container.repository.list_articles_in_range()
    assert len(articles) == 1
    assert articles[0].has_image is True
    stored = container.repository.get_article_image(articles[0].id)
    assert stored is not None
    assert stored.data == png_bytes


def test_full_content_in_rss_skips_article_http_fetch(tmp_path: Path) -> None:
    rss_with_content = b"""<?xml version="1.0" encoding="UTF-8" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Full RSS Feed</title>
  <entry>
    <title>Full Article</title>
    <link href="https://example.com/never-fetched"/>
    <id>full-1</id>
    <content type="html">&lt;p&gt;Full body already embedded in RSS feed.&lt;/p&gt;</content>
  </entry>
</feed>"""
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "app.db")),
        reader={"min_words": 3, "on_demand_processing": False},
        feeds=[
            FeedConfig(
                name="Full",
                url="https://example.com/full.xml",
                category="Tech",
                full_content_in_rss=True,
            ),
        ],
    )
    # Note: https://example.com/never-fetched is NOT in FakeHttpClient; if fetched, it would fail!
    http = FakeHttpClient(
        {
            "https://example.com/full.xml": HttpResponse(
                status_code=200,
                headers={},
                body=rss_with_content,
                final_url="https://example.com/full.xml",
            )
        }
    )
    container = build_app(
        cfg,
        overrides={
            "clock": FixedClock(),
            "http": http,
            "scheduler": ManualScheduler(),
        },
    )
    res = run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        distiller=container.distiller,
        repo=container.repository,
        trigger="cli",
    )
    assert res is not None
    _run, _issue = res
    articles = container.repository.list_articles_in_range()
    assert len(articles) == 1
    article = articles[0]
    assert article.extraction_method == "rss_content"
    assert "Full body already embedded in RSS feed." in (article.extracted_text or "")


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_settings_ui_crud_and_validation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig(server=ServerConfig(db_path=str(tmp_path / "app.db")))
    container = build_app(cfg, overrides={"clock": FixedClock(), "scheduler": ManualScheduler()})
    client = TestClient(create_app(container, config_path=cfg_path, require_auth=False))

    assert client.get("/settings").status_code == 200

    add_resp = client.post(
        "/settings/feeds/add",
        data={
            "name": "Example",
            "url": "https://example.com/rss.xml",
            "category": "Tech",
            "full_content_in_rss": "1",
            "distill_provider": "fake",
            "distill_model": "fake-model",
            "distill_prompt": "Summarize briefly",
        },
        follow_redirects=False,
    )
    assert add_resp.status_code == 303
    assert "https://example.com/rss.xml" in client.get("/settings").text

    edit_resp = client.post(
        "/settings/feeds/update",
        data={
            "original_url": "https://example.com/rss.xml",
            "name": "Example Updated",
            "category": "AI",
            "distill_provider": "fake",
            "distill_model": "fake-v2",
            "distill_prompt": "Updated prompt",
        },
        follow_redirects=False,
    )
    assert edit_resp.status_code == 303
    assert "Example Updated" in client.get("/settings").text

    update_resp = client.post(
        "/settings/update",
        data={
            "title": "My News",
            "output_language": "fr",
            "bootstrap_items_per_feed": "5",
            "max_articles_per_batch": "15",
            "orchestration": "single_pass",
            "distill_chunk_size": "3",
            "title_similarity_threshold": "0.7",
            "recent_window_hours": "48",
            "blocked_keywords": "sponsored\npromo",
            "blocked_regex": r"\bcat\b",
            "triage_system_prompt": "Custom triage",
            "distill_system_prompt": "Custom distill",
        },
        follow_redirects=False,
    )
    assert update_resp.status_code == 303
    assert (tmp_path / "history").exists()

    bad_resp = client.post(
        "/settings/update",
        data={
            "title": "My News",
            "output_language": "fr",
            "bootstrap_items_per_feed": "5",
            "max_articles_per_batch": "15",
            "orchestration": "single_pass",
            "distill_chunk_size": "3",
            "title_similarity_threshold": "0.7",
            "recent_window_hours": "48",
            "blocked_keywords": "",
            "blocked_regex": "[invalid",
            "triage_system_prompt": "",
            "distill_system_prompt": "",
        },
    )
    assert bad_resp.status_code == 400

    del_resp = client.post(
        "/settings/feeds/delete",
        data={"url": "https://example.com/rss.xml"},
        follow_redirects=False,
    )
    assert del_resp.status_code == 303

    for mode, kw in [
        ("always", "Security"),
        ("more", "Linux"),
        ("less", "gossip"),
        ("never", "rumor"),
    ]:
        resp = client.post(
            "/settings/keywords/add",
            data={"keyword": kw, "mode": mode, "return_to": "/issues/1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/issues/1"

    reloaded = client.get("/settings?section=rules").text
    for kw in ("Security", "Linux", "gossip", "rumor"):
        assert kw in reloaded

    for sec in ("feeds", "rules", "llm", "reader", "system", "backups"):
        assert client.get(f"/settings?section={sec}").status_code == 200

    sys_resp = client.post(
        "/settings/update",
        data={
            "section": "system",
            "level": "INFO",
            "max_bytes": "5000000",
            "backup_count": "3",
            "prune_text_after_days": "14",
            "delete_articles_after_days": "60",
            "cleanup_interval_hours": "12",
            "max_runs_retained": "100",
            "max_config_backups": "10",
        },
        follow_redirects=False,
    )
    assert sys_resp.status_code == 303
    reloaded_cfg = load_config(tmp_path / "config.yaml")
    assert reloaded_cfg.retention.prune_text_after_days == 14
    assert reloaded_cfg.retention.delete_articles_after_days == 60
    assert reloaded_cfg.retention.cleanup_interval_hours == 12

    # Per-feed title blocking regex: add, update, and reject invalid regex
    add_rx = client.post(
        "/settings/feeds/add",
        data={
            "name": "Filtered Feed",
            "url": "https://example.com/filtered.xml",
            "category": "Tech",
            "blocked_regex": "^Sponsored:\n\\bDeal\\b",
        },
        follow_redirects=False,
    )
    assert add_rx.status_code == 303
    feeds_html = client.get("/settings?section=feeds").text
    assert "2 title filter(s)" in feeds_html

    bad_rx = client.post(
        "/settings/feeds/update",
        data={
            "original_url": "https://example.com/filtered.xml",
            "name": "Filtered Feed",
            "category": "Tech",
            "blocked_regex": "[invalid",
        },
    )
    assert bad_rx.status_code == 400


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_per_feed_settings_and_refresh_api(tmp_path: Path) -> None:
    import time

    feed_url = "https://example.com/feed.xml"
    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "per_feed.db")),
        feeds=[FeedConfig(name="Feed One", url=feed_url, category="Tech")],
    )
    http = FakeHttpClient(
        responses={
            feed_url: HttpResponse(
                status_code=200,
                body=(
                    b'<?xml version="1.0"?><rss version="2.0"><channel><title>F1</title>'
                    b"<item><title>Story 1</title><link>https://example.com/s1</link>"
                    b"<guid>s1</guid><description>Desc</description></item></channel></rss>"
                ),
                headers={},
                final_url=feed_url,
            )
        }
    )
    container = build_app(
        cfg, overrides={"clock": FixedClock(), "http": http, "scheduler": ManualScheduler()}
    )
    with TestClient(create_app(container, config_path=cfg_path, require_auth=False)) as client:
        assert client.get("/processing").status_code == 404
        assert client.post("/processing/run/fetch").status_code == 404

        # Update per-feed settings via /settings/feeds/update
        upd = client.post(
            "/settings/feeds/update",
            data={
                "original_url": feed_url,
                "name": "Feed One",
                "category": "Tech",
                "refresh_interval_minutes": "15",
                "processing_mode": "extract",
                "max_age_hours": "12",
                "bootstrap_items": "5",
                "blocked_keywords": "sponsor\npromo",
                "blocked_regex": "",
            },
            follow_redirects=False,
        )
        assert upd.status_code == 303
        reloaded = load_config(cfg_path)
        assert reloaded.feeds[0].refresh_interval_minutes == 15
        assert reloaded.feeds[0].processing_mode == "extract"
        assert reloaded.feeds[0].max_age_hours == 12
        assert reloaded.feeds[0].bootstrap_items == 5
        assert reloaded.feeds[0].blocked_keywords == ["sponsor", "promo"]

        # Trigger async refresh for all feeds and poll status
        ref_resp = client.post("/api/feeds/refresh")
        assert ref_resp.status_code == 200
        for _ in range(40):
            status_resp = client.get("/api/feeds/status").json()
            if not status_resp["any_refreshing"] and status_resp["feeds"][0]["last_checked_at"]:
                break
            time.sleep(0.05)

        status_resp = client.get("/api/feeds/status").json()
        assert status_resp["any_refreshing"] is False
        feed_st = status_resp["feeds"][0]
        assert feed_st["refresh_interval_minutes"] == 15
        assert feed_st["processing_mode"] == "extract"
        assert feed_st["last_checked_at"] is not None
        assert feed_st["next_run_at"] is not None
        assert feed_st["unread_count"] == 1

        # Single feed refresh endpoint
        single_resp = client.post(f"/api/feeds/{feed_st['id']}/refresh")
        assert single_resp.status_code == 200
        assert client.post("/api/feeds/999999/refresh").status_code == 404


@pytest.mark.enable_socket  # TestClient creates an internal socketpair on Windows
def test_restore_legacy_compress_backup_succeeds_and_invalid_backup_redirects(
    tmp_path: Path,
) -> None:
    from rss_distill.config import load_config, save_config

    cfg_path = tmp_path / "config.yaml"
    history_dir = tmp_path / "history"
    history_dir.mkdir(parents=True)
    legacy_backup = history_dir / "config.20261201T000000Z.yaml"
    legacy_backup.write_text(
        "llm:\n"
        "  enabled: true\n"
        "  orchestration: single_pass\n"
        "  compress_chunk_size: 4\n"
        "  models:\n"
        "    fast:\n"
        "      provider: fake\n"
        "      model: fake-model\n"
        "  routing:\n"
        "    compress: ['fast']\n"
        "services:\n"
        "  compress_port: 50055\n"
        "feeds:\n"
        "  - name: Legacy Feed\n"
        "    url: https://example.com/legacy.xml\n"
        "    processing_mode: compress\n"
        "    compress_provider: fake\n"
        "    compress_model: legacy-model\n",
        encoding="utf-8",
    )
    bad_backup = history_dir / "config.20261202T000000Z.yaml"
    bad_backup.write_text("bogus_unknown_key: true\n", encoding="utf-8")

    cfg = AppConfig(server={"db_path": str(tmp_path / "app.db")})
    save_config(cfg, cfg_path)
    container = build_app(cfg, overrides={"clock": FixedClock(), "scheduler": ManualScheduler()})
    try:
        client = TestClient(
            create_app(
                container,
                config_path=cfg_path,
                enable_scheduler=False,
                require_auth=False,
            )
        )
        ok_resp = client.post(
            "/settings/backups/restore",
            data={"filename": legacy_backup.name},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 303
        assert "msg=Backup+restored" in ok_resp.headers["location"]
        reloaded = load_config(cfg_path)
        assert reloaded.llm.distill_chunk_size == 4
        assert reloaded.llm.routing.distill == ["fast"]
        assert reloaded.services.distill_port == 50055
        assert reloaded.feeds[0].processing_mode == "distill"
        assert reloaded.feeds[0].distill_model == "legacy-model"

        err_resp = client.post(
            "/settings/backups/restore",
            data={"filename": bad_backup.name},
            follow_redirects=False,
        )
        assert err_resp.status_code == 303
        assert "err=" in err_resp.headers["location"]
    finally:
        container.repository.close()
