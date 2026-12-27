"""Integration tests for on-demand extract/compress endpoints and Reading view removal."""

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from PIL import Image
from tests.fakes import FakeExtractor, FakeHttpClient, FakeLLMProvider, FixedClock

from rss_distill.config import AppConfig, FeedConfig, LLMConfig, ReaderConfig, ServerConfig
from rss_distill.container import AppContainer, build_app
from rss_distill.domain import ArticleCompressionOutput, HttpResponse, NewArticle
from rss_distill.web import create_app

pytestmark = pytest.mark.enable_socket


def _make_client(
    tmp_path: Path,
) -> tuple[TestClient, AppContainer, int, FakeLLMProvider]:
    buf = io.BytesIO()
    Image.new("RGB", (120, 90), color=(30, 90, 180)).save(buf, format="PNG")
    png_bytes = buf.getvalue()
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
        [
            ArticleCompressionOutput(tldr="Concise TLDR.", body="- **Takeaway 1:** detail"),
            ArticleCompressionOutput(tldr="Refreshed TLDR.", body="1. Item one\n2. Item two"),
            ArticleCompressionOutput(tldr="", body="Body-only summary for excerpt."),
        ]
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
    app = create_app(
        container, config_path=tmp_path / "config.yaml", enable_scheduler=False, require_auth=False
    )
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
        assert ">Processing<" not in articles_page.text
        assert "Last run:" not in articles_page.text
        assert "Refresh in progress" not in articles_page.text
        assert "feed-last-run" in articles_page.text
        assert "feed-next-run" in articles_page.text
        soup = BeautifulSoup(articles_page.text, "html.parser")
        view_header = soup.select_one("#articles-view-header")
        filters_panel = soup.select_one("#filters-panel")
        assert view_header is not None
        assert filters_panel is not None
        assert view_header.select_one("#view-feed-meta") is None
        assert filters_panel.select_one("#view-feed-meta") is not None
        assert "feed-refresh-btn" in articles_page.text
        assert "triggerRefreshAllFeeds()" in articles_page.text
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

        # force=1 regenerates via LLM and updates cached compressed_text
        comp_resp_force = client.post(f"/api/articles/{art_id}/compress?force=1")
        assert comp_resp_force.status_code == 200
        assert "Refreshed TLDR." in comp_resp_force.json()["compressed_text"]
        assert "1. Item one" in comp_resp_force.json()["compressed_text"]
        assert len(llm.calls) == 2

        # JSON body {"force": true} also regenerates; invalid JSON returns 400
        bad_json = client.post(
            f"/api/articles/{art_id}/compress",
            content=b"{not-json",
            headers={"content-type": "application/json"},
        )
        assert bad_json.status_code == 400
        comp_resp_json = client.post(
            f"/api/articles/{art_id}/compress",
            json={"force": True},
        )
        assert comp_resp_json.status_code == 200
        assert "Body-only summary for excerpt." in comp_resp_json.json()["compressed_text"]
        assert len(llm.calls) == 3

        # Safe Markdown renderer and Regenerate UI hooks are shipped in /articles
        articles_html = client.get("/articles").text
        assert "renderSafeMarkdown" in articles_html
        assert "appendInlineMarkdown" in articles_html
        assert "triggerForceCompress" in articles_html
        assert "tldr-regenerate-btn" in articles_html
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

        # Default /articles shows empty state when 0 unread, while keeping feed muted in sidebar
        empty_page = client.get("/articles")
        assert empty_page.status_code == 200
        assert "No unread articles found" in empty_page.text
        assert 'data-sidebar-feed-id="' in empty_page.text
        assert "is-muted" in empty_page.text

        # ?show_read=1 sets data-only-unread="0" and data-read-since
        show_read_page = client.get("/articles", params={"show_read": "1"})
        assert show_read_page.status_code == 200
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
        assert 'data-include-ignored="0"' in default_after_ignored.text
        api_no_ignored = client.get("/api/articles").json()
        assert all(a["status"] != "ignored" for a in api_no_ignored["articles"])

        show_ignored_page = client.get("/articles", params={"show_ignored": "1"})
        assert show_ignored_page.status_code == 200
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

        # Mark all read keeps saved article, and Saved stays visible in sidebar with feed
        client.post("/api/articles/mark-read", json={})
        page = client.get("/articles")
        assert page.status_code == 200
        assert 'id="sidebar-link-saved"' in page.text
        assert 'id="sidebar-saved-count"' in page.text
        assert 'id="sidebar-saved-feeds"' in page.text
        assert "Saved" in page.text
        assert "Saved / Read Later" not in page.text
        assert "Protected" not in page.text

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

        # Unsaving clears saved_at and keeps the Saved sidebar item visible in muted state
        unsave_resp = client.post(f"/api/articles/{art_id}/save", json={"saved": False})
        assert unsave_resp.status_code == 200
        unsave_data = unsave_resp.json()
        assert unsave_data["saved_count"] == 0
        assert unsave_data["saved_counts_by_feed"] == {}
        assert unsave_data["article"]["saved_at"] is None
        empty_page = client.get("/articles")
        assert empty_page.status_code == 200
        assert 'id="sidebar-link-saved"' in empty_page.text
        assert "is-muted" in empty_page.text
        assert 'id="sidebar-saved-count"' in empty_page.text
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

        app = create_app(
            container,
            config_path=tmp_path / "config.yaml",
            enable_scheduler=False,
            require_auth=False,
        )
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
        assert 'id="filters-toggle-btn"' in newest_page.text
        assert 'id="filters-panel"' in newest_page.text

        default_api = client.get("/api/articles").json()
        assert [a["id"] for a in default_api["articles"]] == [a_old.id, a_mid.id, a_new.id]

        oldest_api = client.get("/api/articles", params={"sort": "oldest"}).json()
        assert [a["id"] for a in oldest_api["articles"]] == [a_old.id, a_mid.id, a_new.id]

        newest_api = client.get("/api/articles", params={"sort": "newest"}).json()
        assert [a["id"] for a in newest_api["articles"]] == [a_new.id, a_mid.id, a_old.id]

        # HTML filter form submits empty strings for unset hidden inputs (e.g. feed_id="")
        form_newest_page = client.get(
            "/articles",
            params={
                "view": "all",
                "category": "",
                "feed_id": "",
                "from_ts": "",
                "to_ts": "",
                "sort": "newest",
            },
        )
        assert form_newest_page.status_code == 200
        assert 'data-sort-order="newest"' in form_newest_page.text

        empty_feed_api = client.get("/api/articles", params={"feed_id": "", "sort": "newest"})
        assert empty_feed_api.status_code == 200
        assert [a["id"] for a in empty_feed_api.json()["articles"]] == [
            a_new.id,
            a_mid.id,
            a_old.id,
        ]

        assert client.get("/articles", params={"feed_id": "not-an-int"}).status_code == 422
    finally:
        container.repository.close()


def test_sidebar_groups_feeds_and_saved_by_feed_navigation(tmp_path: Path) -> None:
    cfg = AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "sidebar.db")),
        reader=ReaderConfig(on_demand_processing=True),
        llm=LLMConfig(enabled=False),
        feeds=[
            FeedConfig(name="Engadget", url="https://example.com/engadget", category="Tech"),
            FeedConfig(name="HTG", url="https://example.com/htg", category="Tech"),
            FeedConfig(name="La Presse", url="https://example.com/lapresse", category="News"),
        ],
    )
    container = build_app(
        cfg,
        overrides={
            "clock": FixedClock(datetime(2026, 4, 2, 12, 0, tzinfo=UTC)),
            "http": FakeHttpClient({}),
        },
    )
    try:
        now = container.clock.now()
        f_eng = container.repository.upsert_feed("https://example.com/engadget", "Engadget", "Tech")
        f_htg = container.repository.upsert_feed("https://example.com/htg", "HTG", "Tech")
        f_lp = container.repository.upsert_feed("https://example.com/lapresse", "La Presse", "News")
        with container.repository.transaction():
            [a_eng, _a_lp] = container.repository.insert_articles(
                [
                    NewArticle(
                        feed_id=f_eng.id,
                        guid="g-eng",
                        canonical_url="https://example.com/eng-1",
                        url_hash="h-eng-1",
                        uuid="u-eng-1",
                        title="Engadget Story",
                        published_at=now,
                        discovered_at=now,
                        status="pending",
                    ),
                    NewArticle(
                        feed_id=f_lp.id,
                        guid="g-lp",
                        canonical_url="https://example.com/lp-1",
                        url_hash="h-lp-1",
                        uuid="u-lp-1",
                        title="La Presse Story",
                        published_at=now,
                        discovered_at=now,
                        status="pending",
                    ),
                ]
            )
            container.repository.set_article_saved(a_eng.id, now)

        client = TestClient(
            create_app(
                container,
                config_path=tmp_path / "config.yaml",
                enable_scheduler=False,
                require_auth=False,
            )
        )

        page = client.get("/articles")
        assert page.status_code == 200
        assert 'id="drawer-toggle"' in page.text
        assert 'aria-label="Toggle sidebar"' in page.text
        assert 'data-group-category="Tech"' in page.text
        assert 'data-group-category="News"' in page.text
        assert f'data-sidebar-feed-id="{f_htg.id}"' in page.text
        assert f'data-saved-feed-id="{f_eng.id}"' in page.text

        # Category group view & API filtering
        group_page = client.get("/articles", params={"view": "group", "category": "Tech"})
        assert group_page.status_code == 200
        assert 'data-view="group"' in group_page.text
        assert 'data-category="Tech"' in group_page.text
        group_api = client.get("/api/articles", params={"category": "Tech"}).json()
        assert [a["id"] for a in group_api["articles"]] == [a_eng.id]

        # Saved filtered by feed
        saved_feed_page = client.get(
            "/articles", params={"view": "saved", "feed_id": str(f_eng.id)}
        )
        assert saved_feed_page.status_code == 200
        assert "Saved · Engadget" in saved_feed_page.text
        saved_eng = client.get(
            "/api/articles", params={"only_saved": "true", "feed_id": str(f_eng.id)}
        ).json()
        assert [a["id"] for a in saved_eng["articles"]] == [a_eng.id]
        saved_lp = client.get(
            "/api/articles", params={"only_saved": "true", "feed_id": str(f_lp.id)}
        ).json()
        assert saved_lp["articles"] == []

        # Mark group as read only marks feeds in that category
        mark_group = client.post("/api/articles/mark-read", json={"category": "Tech"})
        assert mark_group.status_code == 200
        assert mark_group.json()["updated"] == 1
        assert mark_group.json()["total_unread_count"] == 1
    finally:
        container.repository.close()


def test_mobile_first_redesign_excerpts_and_responsive_shells(tmp_path: Path) -> None:
    from bs4 import BeautifulSoup

    client, container, art_id, _llm = _make_client(tmp_path)
    try:
        feed = container.repository.list_feeds()[0]
        with container.repository.transaction():
            [html_art] = container.repository.insert_articles(
                [
                    NewArticle(
                        feed_id=feed.id,
                        guid="g-html",
                        canonical_url="https://example.com/html-post",
                        url_hash="hash-html",
                        uuid="uuid-html",
                        title="HTML Article",
                        summary="<p>Hello <strong>world</strong> &amp; readers!</p>",
                        rss_text="<p>Hello <strong>world</strong> &amp; readers!</p>",
                        published_at=container.clock.now(),
                        discovered_at=container.clock.now(),
                        status="pending",
                    )
                ]
            )

        # Default (show_article_preview=False): neither unread nor compressed/read rows get preview
        before_list = client.get("/api/articles").json()["articles"]
        html_item = next(a for a in before_list if a["id"] == html_art.id)
        assert html_item["excerpt"] is None

        comp_resp = client.post(f"/api/articles/{art_id}/compress")
        assert comp_resp.status_code == 200
        read_resp = client.post(f"/api/articles/{art_id}/read", json={"read": True})
        assert read_resp.status_code == 200
        after_default_list = client.get("/api/articles", params={"only_unread": "false"}).json()[
            "articles"
        ]
        comp_default_item = next(a for a in after_default_list if a["id"] == art_id)
        assert comp_default_item["is_read"] is True
        assert comp_default_item["excerpt"] is None

        # Verify mobile-first layout structure across /articles, /settings, /diagnostics, /login
        articles_html = client.get("/articles").text
        articles_soup = BeautifulSoup(articles_html, "html.parser")
        body_tag = articles_soup.find("body")
        assert body_tag is not None
        assert "page-articles" in (body_tag.get("class") or [])
        assert articles_soup.find(id="articles-pane-resizer") is not None
        assert articles_soup.find(id="sidebar-pane-resizer") is not None
        app_div = articles_soup.find(id="articles-app")
        assert app_div is not None
        assert app_div.get("data-show-article-preview") == "0"
        assert app_div.get("data-auto-mark-read-mode") == "tldr_and_timer"
        assert app_div.get("data-auto-mark-read-delay") == "3"
        assert app_div.get("data-mobile-after-mark-read") == "back_to_list"
        assert articles_soup.find(id="article-reader") is not None
        assert articles_soup.find(id="mobile-bottom-nav") is None
        assert articles_soup.find(id="theme-toggle-btn") is None
        top_nav = articles_soup.find(id="top-primary-nav")
        assert top_nav is not None
        for nav_key in ("all", "settings"):
            nav_link = top_nav.find("a", attrs={"data-top-nav": nav_key})
            assert nav_link is not None
            assert nav_link.find(class_="nav-icon") is not None
            assert nav_link.find(class_="nav-label") is not None
        for removed_key in ("saved", "diagnostics"):
            assert top_nav.find("a", attrs={"data-top-nav": removed_key}) is None
        assert articles_soup.find(id="nav-more-btn") is not None
        more_menu = articles_soup.find(id="nav-more-menu")
        assert more_menu is not None
        for removed_key in ("saved", "diagnostics"):
            assert more_menu.find("a", attrs={"data-top-nav": removed_key}) is None
        assert articles_soup.find(id="reader-back-btn") is not None
        assert articles_soup.find(id="reader-topbar-meta") is not None
        assert articles_soup.find(class_="reader-mobile-bar") is None
        reader_topbar = articles_soup.find(class_="reader-topbar")
        assert reader_topbar is not None
        for action_id in (
            "reader-save-btn",
            "reader-orig-btn",
            "reader-share-btn",
            "reader-read-btn",
        ):
            action_el = reader_topbar.find(id=action_id)
            assert action_el is not None
            assert action_el.find(class_="btn-label") is not None
            svg_el = action_el.find("svg")
            assert svg_el is not None
            assert svg_el.get("width") == "16"
            assert svg_el.get("height") == "16"
            assert svg_el.get("viewbox") == "0 0 24 24"
            assert svg_el.get("stroke-width") == "2"
        read_btn_el = articles_soup.find(id="reader-read-btn")
        assert read_btn_el is not None
        read_circle = read_btn_el.find("circle")
        assert read_circle is not None
        assert read_circle.get("r") == "9"
        assert ".reader-pill-btn svg" in articles_html
        assert ".reader-pill-btn .btn-label" in articles_html
        assert "--icon-btn-size: 38px;" in articles_html
        assert articles_soup.find(class_="reader-nav-group") is None
        assert articles_soup.find(id="reader-pos-label") is None
        assert articles_soup.find(id="reader-prev-btn") is None
        assert articles_soup.find(id="reader-next-btn") is None
        assert ".reader-nav-group" not in articles_html
        assert ".reader-pos-label" not in articles_html
        assert "reader-prev-btn" not in articles_html
        assert "reader-next-btn" not in articles_html
        assert ".reader-topbar-time-mobile" in articles_html
        assert ".reader-topbar-time-desktop" in articles_html
        assert "triggerAutoCompress" in articles_html
        assert "evaluateAutoMarkRead" in articles_html
        assert "shareArticle" in articles_html
        assert "copyTextToClipboard" in articles_html
        assert "navigator.share" in articles_html
        assert ".reader-pill-btn.is-copied" in articles_html
        assert "badge-read-state" not in articles_html
        assert "if (showSourcePill && item.feed_name)" in articles_html
        assert ".article-row.article-read .article-source-label" in articles_html
        assert ".list-end-actions" in articles_html
        assert ".list-end-mark-all-btn" in articles_html
        assert ".list-end-caption" in articles_html
        assert "list-end-mark-all-read-btn" in articles_html
        assert "renderListEndActions" in articles_html
        assert "markAllVisibleAsRead" in articles_html
        assert "load-more-btn" not in articles_html
        assert "IntersectionObserver" in articles_html
        assert "list-load-more-sentinel" in articles_html
        assert "loadMoreArticles" in articles_html
        assert "syncLoadMoreObserver" in articles_html
        assert "font-size: 0.96rem;" in articles_html
        assert "font-size: 1.12rem;" in articles_html

        # Reader articles settings live in the articles list settings menu
        assert articles_soup.find(id="reader-settings-toggle-btn") is not None
        settings_panel = articles_soup.find(id="reader-settings-panel")
        assert settings_panel is not None
        assert settings_panel.find("select", attrs={"name": "auto_mark_read_mode"}) is not None
        assert (
            settings_panel.find("input", attrs={"name": "auto_mark_read_delay_seconds"}) is not None
        )
        assert settings_panel.find("select", attrs={"name": "mobile_after_mark_read"}) is not None
        assert settings_panel.find("select", attrs={"name": "share_button_action"}) is not None
        assert settings_panel.find("input", attrs={"name": "show_article_preview"}) is not None
        assert "After TL;DR loads + delay" in settings_panel.text
        assert "Go back to article list" in settings_panel.text
        assert "Native share (copy fallback)" in settings_panel.text

        # Enabling show_article_preview=True & share_button_action="copy" updates state
        enable_resp = client.post(
            "/api/reader/settings",
            json={
                "show_article_preview": True,
                "auto_mark_read_mode": container.config.reader.auto_mark_read_mode,
                "auto_mark_read_delay_seconds": (
                    container.config.reader.auto_mark_read_delay_seconds
                ),
                "mobile_after_mark_read": container.config.reader.mobile_after_mark_read,
                "share_button_action": "copy",
            },
        )
        assert enable_resp.status_code == 200
        assert enable_resp.json()["show_article_preview"] is True
        assert enable_resp.json()["share_button_action"] == "copy"
        bad_resp = client.post(
            "/api/reader/settings",
            json={"auto_mark_read_mode": "invalid"},
        )
        assert bad_resp.status_code == 400
        bad_share_resp = client.post(
            "/api/reader/settings",
            json={"share_button_action": "invalid"},
        )
        assert bad_share_resp.status_code == 400
        preview_list = client.get("/api/articles", params={"only_unread": "false"}).json()[
            "articles"
        ]
        unread_preview_item = next(a for a in preview_list if a["id"] == html_art.id)
        read_preview_item = next(a for a in preview_list if a["id"] == art_id)
        assert unread_preview_item["is_read"] is False
        assert unread_preview_item["excerpt"] == "Hello world & readers!"
        assert read_preview_item["is_read"] is True
        assert read_preview_item["excerpt"] == "Concise TLDR."
        enabled_app_div = BeautifulSoup(client.get("/articles").text, "html.parser").find(
            id="articles-app"
        )
        assert enabled_app_div is not None
        assert enabled_app_div.get("data-show-article-preview") == "1"
        assert enabled_app_div.get("data-share-button-action") == "copy"
        copy_soup = BeautifulSoup(client.get("/articles").text, "html.parser")
        copy_share_btn = copy_soup.find(id="reader-share-btn")
        assert copy_share_btn is not None
        copy_label = copy_share_btn.find(class_="btn-label")
        assert copy_label is not None
        assert copy_label.text == "Copy link"
        assert copy_share_btn.find("rect") is not None

        settings_soup = BeautifulSoup(client.get("/settings").text, "html.parser")
        settings_pills = settings_soup.find("nav", class_="settings-pills")
        assert settings_pills is not None
        assert settings_pills.find("a", href="/settings?section=diagnostics") is not None
        assert settings_soup.find(id="mobile-bottom-nav") is None
        assert settings_soup.find(id="top-primary-nav") is not None

        appearance_soup = BeautifulSoup(
            client.get("/settings", params={"section": "appearance"}).text, "html.parser"
        )
        picker = appearance_soup.find(id="appearance-theme-picker")
        assert picker is not None
        for choice in ("system", "light", "dark"):
            assert picker.find("button", attrs={"data-theme-choice": choice}) is not None

        reader_settings_soup = BeautifulSoup(
            client.get("/settings", params={"section": "reader"}).text, "html.parser"
        )
        assert reader_settings_soup.find("select", attrs={"name": "auto_mark_read_mode"}) is None
        assert (
            reader_settings_soup.find("input", attrs={"name": "auto_mark_read_delay_seconds"})
            is None
        )
        assert reader_settings_soup.find("select", attrs={"name": "mobile_after_mark_read"}) is None
        assert reader_settings_soup.find("input", attrs={"name": "show_article_preview"}) is None

        diag_settings_soup = BeautifulSoup(
            client.get("/settings", params={"section": "diagnostics"}).text, "html.parser"
        )
        assert diag_settings_soup.find("table", class_="data-table") is not None
        assert diag_settings_soup.find("td", attrs={"data-label": "Feed"}) is not None
        diag_filter_form = diag_settings_soup.find("form", attrs={"action": "/settings"})
        assert diag_filter_form is not None
        assert (
            diag_filter_form.find("input", attrs={"name": "section", "value": "diagnostics"})
            is not None
        )

        diag_soup = BeautifulSoup(client.get("/diagnostics").text, "html.parser")
        assert diag_soup.find("table", class_="data-table") is not None
        assert diag_soup.find("td", attrs={"data-label": "Feed"}) is not None
        assert diag_soup.find(id="mobile-bottom-nav") is None
        assert diag_soup.find(id="top-primary-nav") is not None
        assert diag_soup.find("nav", class_="settings-pills") is not None

        login_soup = BeautifulSoup(client.get("/login").text, "html.parser")
        assert login_soup.find(id="mobile-bottom-nav") is None
        assert login_soup.find(id="top-primary-nav") is None
        assert login_soup.find(id="theme-toggle-btn") is None
    finally:
        container.repository.close()
