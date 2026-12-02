"""Integration tests for on-demand extract/compress endpoints and Reading view removal."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.fakes import FakeExtractor, FakeHttpClient, FakeLLMProvider, FixedClock

from rss_distill.config import AppConfig, FeedConfig, LLMConfig, ReaderConfig, ServerConfig
from rss_distill.container import AppContainer, build_app
from rss_distill.domain import ArticleCompressionOutput, HttpResponse, NewArticle
from rss_distill.web import create_app

pytestmark = pytest.mark.enable_socket


def _make_client(
    tmp_path: Path,
) -> tuple[TestClient, AppContainer, int, FakeLLMProvider]:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    http = FakeHttpClient(
        {
            "https://example.com/img.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=png_bytes,
                final_url="https://example.com/img.png",
            )
        }
    )
    extractor = FakeExtractor(method="trafilatura")
    llm = FakeLLMProvider(
        [ArticleCompressionOutput(tldr="Concise TLDR.", key_points=["Takeaway 1"])]
    )
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "web.db")),
        reader=ReaderConfig(on_demand_processing=True),
        llm=LLMConfig(enabled=False),
        feeds=[FeedConfig(name="Tech", url="https://example.com/feed.xml")],
    )
    container = build_app(
        cfg,
        overrides={
            "http": http,
            "extractor": extractor,
            "clock": FixedClock(),
            "compress_provider_resolver": lambda _p, _m: llm,
        },
    )
    feed = container.repository.upsert_feed("https://example.com/feed.xml", "Tech", "Tech")
    inserted = container.repository.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g1",
                canonical_url="https://example.com/a1",
                url_hash="hash-a1",
                uuid="uuid-a1",
                title="Test Article",
                summary="Short summary",
                rss_content="RSS content",
                rss_text="RSS content",
                image_url="https://example.com/img.png",
                published_at=container.clock.now(),
                discovered_at=container.clock.now(),
                status="pending",
            )
        ]
    )
    app = create_app(container, enable_scheduler=False)
    return TestClient(app), container, int(inserted[0].id), llm


def test_root_redirects_to_articles_and_reading_tab_is_removed(tmp_path: Path) -> None:
    client, container, _art_id, _llm = _make_client(tmp_path)
    try:
        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/articles"

        articles_page = client.get("/articles")
        assert articles_page.status_code == 200
        assert ">Reading<" not in articles_page.text
        assert "TL;DR" in articles_page.text
        assert "Full Article" in articles_page.text
        assert "Extract & Compress" not in articles_page.text
    finally:
        container.repository.close()


def test_on_demand_extract_and_compress_endpoints(tmp_path: Path) -> None:
    client, container, art_id, llm = _make_client(tmp_path)
    try:
        assert client.post("/api/articles/999999/extract").status_code == 404
        assert client.post("/api/articles/999999/compress").status_code == 404

        ext_resp = client.post(f"/api/articles/{art_id}/extract")
        assert ext_resp.status_code == 200
        ext_data = ext_resp.json()
        assert ext_data["extracted_text"] == "RSS content"
        assert ext_data["has_image"] is True
        assert ext_data["compressed_text"] is None

        comp_resp = client.post(f"/api/articles/{art_id}/compress")
        assert comp_resp.status_code == 200
        comp_data = comp_resp.json()
        assert "Concise TLDR." in comp_data["compressed_text"]
        assert comp_data["has_image"] is True
        assert len(llm.calls) == 1

        # Second call is served from SQLite cache with no extra LLM call
        comp_resp_2 = client.post(f"/api/articles/{art_id}/compress")
        assert comp_resp_2.status_code == 200
        assert len(llm.calls) == 1
    finally:
        container.repository.close()


def test_read_state_counters_and_mark_read_endpoints(tmp_path: Path) -> None:
    client, container, art_id, _llm = _make_client(tmp_path)
    try:
        feed = container.repository.list_feeds()[0]
        container.repository.insert_articles(
            [
                NewArticle(
                    feed_id=feed.id,
                    guid="g2",
                    canonical_url="https://example.com/a2",
                    url_hash="hash-a2",
                    uuid="uuid-a2",
                    title="Second Article",
                    published_at=container.clock.now(),
                    discovered_at=container.clock.now(),
                    status="pending",
                )
            ]
        )

        page = client.get("/articles")
        assert page.status_code == 200
        assert "2 new" in page.text
        assert "Mark all as read" in page.text
        assert "Show mark as read articles" in page.text
        assert "Show ignored articles" in page.text
        assert "Unread only" not in page.text
        assert 'data-only-unread="1"' in page.text
        assert 'data-include-ignored="0"' in page.text
        assert "0 extracted" not in page.text
        assert "0 compressed" not in page.text
        assert 'item.status !== "pending"' in page.text
        assert "createExtractedIconBadge" in page.text

        assert client.post("/api/articles/999999/read", json={"read": True}).status_code == 404

        read_resp = client.post(f"/api/articles/{art_id}/read", json={"read": True})
        assert read_resp.status_code == 200
        read_data = read_resp.json()
        assert read_data["article"]["read_at"] is not None
        assert read_data["feed_unread_count"] == 1
        assert read_data["total_unread_count"] == 1

        only_unread_list = client.get("/api/articles", params={"only_unread": "true"}).json()
        assert len(only_unread_list["articles"]) == 1
        assert only_unread_list["articles"][0]["id"] != art_id

        # Mark an older read timestamp on art_id; read_since=today should exclude it
        yesterday = container.clock.now() - timedelta(days=1)
        with container.repository.transaction():
            container.repository.set_article_read(art_id, yesterday)
        today_start = container.clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        since_list = client.get(
            "/api/articles", params={"read_since": today_start.isoformat()}
        ).json()
        assert [a["id"] for a in since_list["articles"]] != [art_id]
        assert len(since_list["articles"]) == 1

        # Mark art_id read today; show_read=1 includes it, while default hides it once all are read
        with container.repository.transaction():
            container.repository.set_article_read(art_id, container.clock.now())

        mark_all_resp = client.post("/api/articles/mark-read", json={"feed_id": feed.id})
        assert mark_all_resp.status_code == 200
        mark_data = mark_all_resp.json()
        assert mark_data["updated"] == 1
        assert mark_data["feed_unread_count"] == 0
        assert mark_data["total_unread_count"] == 0

        # Default /articles hides feeds with 0 unread articles
        empty_page = client.get("/articles")
        assert empty_page.status_code == 200
        assert "No unread articles found" in empty_page.text
        assert '<details class="category-section feed-lazy"' not in empty_page.text

        # ?show_read=1 shows the feed with today's read articles
        show_read_page = client.get("/articles", params={"show_read": "1"})
        assert show_read_page.status_code == 200
        assert '<details class="category-section feed-lazy"' in show_read_page.text
        assert 'data-only-unread="0"' in show_read_page.text
        assert f'data-read-since="{today_start.isoformat()}"' in show_read_page.text

        # Ignored articles are hidden by default; shown when show_ignored=1
        with container.repository.transaction():
            container.repository.insert_articles(
                [
                    NewArticle(
                        feed_id=feed.id,
                        guid="g-ignored",
                        canonical_url="https://example.com/ignored",
                        url_hash="hash-ignored",
                        uuid="uuid-ignored",
                        title="Ignored Article",
                        published_at=container.clock.now(),
                        discovered_at=container.clock.now(),
                        status="ignored",
                        ignore_reason="too_old",
                    )
                ]
            )
        default_after_ignored = client.get("/articles")
        assert default_after_ignored.status_code == 200
        assert '<details class="category-section feed-lazy"' not in default_after_ignored.text
        api_no_ignored = client.get("/api/articles").json()
        assert all(a["status"] != "ignored" for a in api_no_ignored["articles"])

        show_ignored_page = client.get("/articles", params={"show_ignored": "1"})
        assert show_ignored_page.status_code == 200
        assert '<details class="category-section feed-lazy"' in show_ignored_page.text
        assert 'data-include-ignored="1"' in show_ignored_page.text
        api_with_ignored = client.get("/api/articles", params={"include_ignored": "true"}).json()
        assert any(a["title"] == "Ignored Article" for a in api_with_ignored["articles"])

        diag = client.get("/diagnostics")
        assert diag.status_code == 200
        assert "Feed Statistics" in diag.text
    finally:
        container.repository.close()


def test_save_unsave_api_and_saved_super_feed_ui(tmp_path: Path) -> None:
    from rss_distill.pipeline import run_retention_cleanup

    client, container, art_id, llm = _make_client(tmp_path)
    try:
        assert client.post("/api/articles/999999/save", json={"saved": True}).status_code == 404

        save_resp = client.post(f"/api/articles/{art_id}/save", json={"saved": True})
        assert save_resp.status_code == 200
        save_data = save_resp.json()
        assert save_data["saved_count"] == 1
        assert save_data["warning"] is None
        assert save_data["article"]["saved_at"] is not None
        assert save_data["article"]["extracted_text"] == "RSS content"
        assert "Concise TLDR." in save_data["article"]["compressed_text"]
        assert save_data["article"]["has_image"] is True
        assert len(llm.calls) == 1

        # Mark all read does not unsave the article, and Saved super-feed remains visible
        client.post("/api/articles/mark-read", json={})
        page = client.get("/articles")
        assert page.status_code == 200
        assert 'id="saved-feed-section"' in page.text
        assert "Saved / Read Later" in page.text
        assert 'id="saved-count-badge"' in page.text

        saved_api = client.get(
            "/api/articles",
            params={"only_saved": "true", "only_unread": "true"},
        ).json()
        assert len(saved_api["articles"]) == 1
        assert saved_api["articles"][0]["id"] == art_id
        assert saved_api["articles"][0]["is_saved"] is True
        assert saved_api["articles"][0]["feed_name"] == "Tech"

        # Retention cleanup past 90d preserves saved article, text, and image
        future_clock = container.clock
        assert hasattr(future_clock, "advance")
        future_clock.advance(days=120)
        cleanup = run_retention_cleanup(
            config=container.config, clock=container.clock, repo=container.repository
        )
        assert cleanup.pruned_article_text == 0
        assert cleanup.deleted_articles == 0
        assert container.repository.get_article(art_id) is not None
        assert container.repository.get_article_image(art_id) is not None

        # Unsaving clears saved_at and hides the Saved section
        unsave_resp = client.post(f"/api/articles/{art_id}/save", json={"saved": False})
        assert unsave_resp.status_code == 200
        unsave_data = unsave_resp.json()
        assert unsave_data["saved_count"] == 0
        assert unsave_data["article"]["saved_at"] is None
    finally:
        container.repository.close()


def test_articles_sort_order_ui_and_api(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "sort.db")),
        reader=ReaderConfig(on_demand_processing=True),
        llm=LLMConfig(enabled=False),
        feeds=[FeedConfig(name="Tech", url="https://example.com/rss")],
    )
    container = build_app(
        cfg,
        overrides={
            "clock": FixedClock(datetime(2026, 4, 2, 12, 0, tzinfo=UTC)),
            "http": FakeHttpClient({}),
        },
    )
    try:
        feed = container.repository.upsert_feed("https://example.com/rss", "Tech", "Tech")
        t_old = datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
        t_mid = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
        t_new = datetime(2026, 4, 2, 8, 0, tzinfo=UTC)
        with container.repository.transaction():
            [a_old, a_mid, a_new] = container.repository.insert_articles(
                [
                    NewArticle(
                        feed_id=feed.id,
                        guid="g-old",
                        canonical_url="https://example.com/old",
                        url_hash="h-old",
                        uuid="u-old",
                        title="Old Article",
                        published_at=t_old,
                        discovered_at=t_new,
                        status="pending",
                    ),
                    NewArticle(
                        feed_id=feed.id,
                        guid="g-mid",
                        canonical_url="https://example.com/mid",
                        url_hash="h-mid",
                        uuid="u-mid",
                        title="Mid Article",
                        published_at=t_mid,
                        discovered_at=t_mid,
                        status="pending",
                    ),
                    NewArticle(
                        feed_id=feed.id,
                        guid="g-new",
                        canonical_url="https://example.com/new",
                        url_hash="h-new",
                        uuid="u-new",
                        title="New Article",
                        published_at=t_new,
                        discovered_at=t_old,
                        status="pending",
                    ),
                ]
            )

        app = create_app(container, enable_scheduler=False)
        client = TestClient(app)

        default_page = client.get("/articles")
        assert default_page.status_code == 200
        assert 'id="filter-sort-order"' in default_page.text
        assert 'option value="oldest" selected' in default_page.text
        assert 'data-sort-order="oldest"' in default_page.text

        newest_page = client.get("/articles", params={"sort": "newest"})
        assert newest_page.status_code == 200
        assert 'option value="newest" selected' in newest_page.text
        assert 'data-sort-order="newest"' in newest_page.text
        assert "/articles?preset=today&amp;sort=newest" in newest_page.text

        default_api = client.get("/api/articles").json()
        assert [a["id"] for a in default_api["articles"]] == [a_old.id, a_mid.id, a_new.id]

        oldest_api = client.get("/api/articles", params={"sort": "oldest"}).json()
        assert [a["id"] for a in oldest_api["articles"]] == [a_old.id, a_mid.id, a_new.id]

        newest_api = client.get("/api/articles", params={"sort": "newest"}).json()
        assert [a["id"] for a in newest_api["articles"]] == [a_new.id, a_mid.id, a_old.id]
    finally:
        container.repository.close()
