"""Integration tests for pipeline.run_once and FastAPI web UI."""

from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from tests.fakes import FakeHttpClient, FixedClock, ManualScheduler

from less_news.config import AppConfig, FeedConfig, ServerConfig
from less_news.container import build_app
from less_news.domain import HttpResponse
from less_news.pipeline import run_once
from less_news.ports import HttpError
from less_news.web import create_app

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

    # Run 1 creates an Issue even though one feed failed
    res1 = run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        compressor=container.compressor,
        repo=container.repository,
        trigger="cli",
    )
    assert res1 is not None
    run1, issue1 = res1
    assert run1.status == "partial"
    assert run1.feeds_ok == 1
    assert run1.feeds_failed == 1
    assert issue1 is not None
    assert issue1.story_count == 1

    # Run 2 on the same fixtures creates NO Issue
    res2 = run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        compressor=container.compressor,
        repo=container.repository,
        trigger="cli",
    )
    assert res2 is not None
    _run2, issue2 = res2
    assert issue2 is None

    # Web UI routes
    client = TestClient(create_app(container))
    root_resp = client.get("/", follow_redirects=False)
    assert root_resp.status_code == 302
    assert root_resp.headers["location"] == f"/issues/{issue1.id}"

    issue_resp = client.get(f"/issues/{issue1.id}")
    assert issue_resp.status_code == 200
    assert "<script>alert(1)</script>" not in issue_resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in issue_resp.text
    assert "category-section" in issue_resp.text
    assert "All sources in Tech" in issue_resp.text
    assert "Sources (1)" in issue_resp.text

    soup = BeautifulSoup(issue_resp.text, "html.parser")
    assert soup.find("h1") is not None

    opened_view = container.repository.get_issue(issue1.id)
    assert opened_view is not None
    assert opened_view.issue.opened_at is not None

    archive_resp = client.get("/issues")
    assert archive_resp.status_code == 200
    assert f"Issue #{issue1.id}" in archive_resp.text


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
        reader={"min_words": 3},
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
        compressor=container.compressor,
        repo=container.repository,
        trigger="cli",
    )
    assert res is not None
    _run, issue = res
    assert issue is not None
    view = container.repository.get_issue(issue.id)
    assert view is not None
    article = next(iter(view.articles_by_id.values()))
    assert article.extraction_method == "rss_content"
    assert "Full body already embedded in RSS feed." in (article.text or "")


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_settings_ui_crud_and_validation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig(server=ServerConfig(db_path=str(tmp_path / "app.db")))
    container = build_app(cfg, overrides={"clock": FixedClock(), "scheduler": ManualScheduler()})
    client = TestClient(create_app(container, config_path=cfg_path))

    assert client.get("/settings").status_code == 200

    add_resp = client.post(
        "/settings/feeds/add",
        data={
            "name": "Example",
            "url": "https://example.com/rss.xml",
            "category": "Tech",
            "full_content_in_rss": "1",
        },
        follow_redirects=False,
    )
    assert add_resp.status_code == 303
    assert "https://example.com/rss.xml" in client.get("/settings").text

    update_resp = client.post(
        "/settings/update",
        data={
            "title": "My News",
            "output_language": "fr",
            "bootstrap_items_per_feed": "5",
            "max_articles_per_batch": "15",
            "orchestration": "single_pass",
            "compress_chunk_size": "3",
            "title_similarity_threshold": "0.7",
            "recent_window_hours": "48",
            "blocked_keywords": "sponsored\npromo",
            "blocked_regex": r"\bcat\b",
            "triage_system_prompt": "Custom triage",
            "compress_system_prompt": "Custom compress",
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
            "compress_chunk_size": "3",
            "title_similarity_threshold": "0.7",
            "recent_window_hours": "48",
            "blocked_keywords": "",
            "blocked_regex": "[invalid",
            "triage_system_prompt": "",
            "compress_system_prompt": "",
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

    for sec in ("feeds", "rules", "llm", "reader", "backups"):
        assert client.get(f"/settings?section={sec}").status_code == 200


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_processing_page_runs_all_vertical_steps(tmp_path: Path) -> None:
    cfg = AppConfig(server=ServerConfig(db_path=str(tmp_path / "proc.db")))
    container = build_app(cfg, overrides={"clock": FixedClock(), "scheduler": ManualScheduler()})
    client = TestClient(create_app(container))

    assert client.get("/processing").status_code == 200
    for step in ("fetch", "extract", "dedupe", "rank", "compress", "run-once"):
        resp = client.post(f"/processing/run/{step}", follow_redirects=False)
        assert resp.status_code == 303
    assert "Pipeline Processing" in client.get("/processing").text
