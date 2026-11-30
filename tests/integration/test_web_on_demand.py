"""Integration tests for on-demand extract/compress endpoints and Reading view removal."""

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
        assert "Extract & Compress" in articles_page.text
        assert "Extract Only" in articles_page.text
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
        assert "Unread only" in page.text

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

        mark_all_resp = client.post("/api/articles/mark-read", json={"feed_id": feed.id})
        assert mark_all_resp.status_code == 200
        mark_data = mark_all_resp.json()
        assert mark_data["updated"] == 1
        assert mark_data["feed_unread_count"] == 0
        assert mark_data["total_unread_count"] == 0

        diag = client.get("/diagnostics")
        assert diag.status_code == 200
        assert "Feed Statistics" in diag.text
    finally:
        container.repository.close()
