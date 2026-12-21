"""Unit tests for on-demand single-article extraction, compression, and fetch-only runs."""

from pathlib import Path

from rss_distill.config import AppConfig, FeedConfig, LLMConfig, ReaderConfig, ServerConfig
from rss_distill.container import AppContainer, build_app
from rss_distill.domain import (
    ArticleCompressionOutput,
    Extraction,
    HttpResponse,
    NewArticle,
)
from rss_distill.pipeline import (
    extract_and_compress_article,
    extract_single_article,
    run_once,
)
from tests.fakes import FakeExtractor, FakeHttpClient, FakeLLMProvider, FixedClock


def _make_config(tmp_path: Path, *, on_demand: bool = True) -> AppConfig:
    return AppConfig(
        server=ServerConfig(db_path=str(tmp_path / "test.db")),
        reader=ReaderConfig(on_demand_processing=on_demand),
        llm=LLMConfig(enabled=False),
        feeds=[FeedConfig(name="Tech", url="https://example.com/feed.xml")],
    )


def _insert_pending_article(container: AppContainer, url: str = "https://example.com/a1") -> int:
    feed = container.repository.upsert_feed("https://example.com/feed.xml", "Tech", "Tech")
    inserted = container.repository.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g1",
                canonical_url=url,
                url_hash=f"hash-{url}",
                uuid="uuid-1",
                title="Test Article",
                summary="Short summary",
                rss_content="Full RSS content",
                rss_text="Full RSS content",
                image_url="https://example.com/img.png",
                published_at=container.clock.now(),
                discovered_at=container.clock.now(),
                status="pending",
            )
        ]
    )
    return int(inserted[0].id)


def test_extract_single_article_is_idempotent_and_caches_image(tmp_path: Path) -> None:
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
    container = build_app(
        _make_config(tmp_path),
        overrides={"http": http, "extractor": extractor, "clock": FixedClock()},
    )
    try:
        art_id = _insert_pending_article(container)
        first = extract_single_article(
            art_id,
            config=container.config,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            image_processor=None,
        )
        assert first is not None
        assert first.extracted_text == "Full RSS content"
        assert first.has_image is True

        second = extract_single_article(
            art_id,
            config=container.config,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            image_processor=None,
        )
        assert second is not None
        assert second.extracted_text == "Full RSS content"
        assert second.attempts == first.attempts
    finally:
        container.repository.close()


def test_extract_and_compress_article_runs_image_in_parallel_and_caches(tmp_path: Path) -> None:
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
        [
            ArticleCompressionOutput(
                tldr="One sentence.",
                body="1. **Point 1** — detail\n2. **Point 2** — detail",
            ),
            ArticleCompressionOutput(
                tldr="Regenerated sentence.",
                body="- Fresh formatted brief",
            ),
        ]
    )
    container = build_app(
        _make_config(tmp_path),
        overrides={
            "http": http,
            "extractor": extractor,
            "clock": FixedClock(),
            "compress_provider_resolver": lambda _p, _m: llm,
        },
    )
    try:
        art_id = _insert_pending_article(container)
        first = extract_and_compress_article(
            art_id,
            config=container.config,
            clock=container.clock,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            provider_resolver=container.compress_provider_resolver,
            image_processor=None,
        )
        assert first is not None
        assert first.extracted_text == "Full RSS content"
        assert first.compressed_text is not None
        assert "One sentence." in first.compressed_text
        assert first.has_image is True
        assert len(llm.calls) == 1

        second = extract_and_compress_article(
            art_id,
            config=container.config,
            clock=container.clock,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            provider_resolver=container.compress_provider_resolver,
            image_processor=None,
        )
        assert second is not None
        assert second.compressed_text == first.compressed_text
        assert len(llm.calls) == 1

        forced = extract_and_compress_article(
            art_id,
            config=container.config,
            clock=container.clock,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            provider_resolver=container.compress_provider_resolver,
            image_processor=None,
            force=True,
        )
        assert forced is not None
        assert forced.compressed_text is not None
        assert "Regenerated sentence." in forced.compressed_text
        assert "Fresh formatted brief" in forced.compressed_text
        assert len(llm.calls) == 2
    finally:
        container.repository.close()


def test_run_once_skips_extract_and_compress_when_on_demand_enabled(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Tech</title>
      <item><title>Story 1</title><link>https://example.com/s1</link><guid>s1</guid></item>
    </channel></rss>"""
    http = FakeHttpClient(
        {
            "https://example.com/feed.xml": HttpResponse(
                status_code=200,
                headers={"content-type": "application/rss+xml"},
                body=rss_xml,
                final_url="https://example.com/feed.xml",
            )
        }
    )
    extractor = FakeExtractor(method="trafilatura")
    container = build_app(
        _make_config(tmp_path, on_demand=True),
        overrides={"http": http, "extractor": extractor, "clock": FixedClock()},
    )
    try:
        res = run_once(
            config=container.config,
            clock=container.clock,
            http=container.http,
            feed_parser=container.feed_parser,
            extractor=container.extractor,
            deduplicator=container.deduplicator,
            compressor=container.compressor,
            repo=container.repository,
            trigger="manual",
        )
        assert res is not None
        run, _issue = res
        assert run.new_articles == 1
        assert run.llm_input_tokens == 0
        articles = container.repository.list_articles_in_range(limit=10)
        assert len(articles) == 1
        assert articles[0].extracted_text is None
        assert articles[0].compressed_text is None
        _ = Extraction
    finally:
        container.repository.close()


def test_extract_and_compress_preserves_concurrent_read_state(tmp_path: Path) -> None:
    from pydantic import BaseModel

    from rss_distill.domain import LLMRequest, LLMResponse

    clock = FixedClock()
    container: AppContainer | None = None
    target_id = 0

    class ConcurrentReadProvider:
        def generate[T: BaseModel](self, req: LLMRequest[T]) -> LLMResponse[T]:
            assert container is not None
            with container.repository.transaction():
                container.repository.set_article_read(target_id, clock.now())
            out = req.output_schema.model_validate(
                {"tldr": "Fresh TLDR.", "body": "- Point A\n- Point B"}
            )
            return LLMResponse(
                output=out,
                provider="fake",
                model="fake-model",
                input_tokens=10,
                output_tokens=5,
            )

    provider = ConcurrentReadProvider()
    container = build_app(
        _make_config(tmp_path),
        overrides={
            "http": FakeHttpClient({}),
            "extractor": FakeExtractor(method="trafilatura"),
            "clock": clock,
            "compress_provider_resolver": lambda _p, _m: provider,
        },
    )
    try:
        target_id = _insert_pending_article(container)
        updated = extract_and_compress_article(
            target_id,
            config=container.config,
            clock=container.clock,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            provider_resolver=container.compress_provider_resolver,
            image_processor=None,
        )
        assert updated is not None
        assert updated.compressed_text is not None
        assert updated.read_at == clock.now()
    finally:
        container.repository.close()
