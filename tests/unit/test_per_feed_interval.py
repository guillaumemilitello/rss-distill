"""Tests for per-feed refresh_interval_minutes, processing_mode, max_age_hours, and bootstrap."""

from datetime import UTC, datetime, timedelta

from rss_distill.adapters.feed_feedparser import FeedparserParser
from rss_distill.config import (
    AppConfig,
    FeedConfig,
    ReaderConfig,
    min_active_refresh_interval,
    planned_next_run_at,
)
from rss_distill.container import build_app
from rss_distill.domain import ArticleCompressionOutput, HttpResponse
from rss_distill.pipeline import fetch_stage, refresh_feed
from rss_distill.steps import CompressStep, ExtractStep, FetchStep, inspect_all_steps
from tests.fakes import (
    FakeExtractor,
    FakeFeedParser,
    FakeHttpClient,
    FakeLLMProvider,
    FakeRepository,
    FixedClock,
    ManualScheduler,
)


def _minimal_rss(title: str) -> bytes:
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<title>Feed</title><item><title>{title}</title>"
        f"<link>https://example.com/{title}</link>"
        f"<guid>{title}</guid></item></channel></rss>"
    ).encode()


def test_fetch_stage_respects_per_feed_and_default_intervals() -> None:
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    clock = FixedClock(t0)
    repo = FakeRepository()
    fast_url = "https://example.com/fast.xml"
    default_url = "https://example.com/default.xml"

    config = AppConfig(
        reader=ReaderConfig(refresh_interval_minutes=60),
        feeds=[
            FeedConfig(name="Fast", url=fast_url, refresh_interval_minutes=15),
            FeedConfig(name="Default", url=default_url),
        ],
    )
    http = FakeHttpClient(
        responses={
            fast_url: HttpResponse(
                status_code=200, body=_minimal_rss("a"), headers={}, final_url=fast_url
            ),
            default_url: HttpResponse(
                status_code=200, body=_minimal_rss("b"), headers={}, final_url=default_url
            ),
        }
    )
    parser = FakeFeedParser()

    # Initial run at t0: both feeds have never been checked -> both fetched.
    ok, failed, _ = fetch_stage(
        config=config, clock=clock, http=http, feed_parser=parser, repo=repo
    )
    assert (ok, failed) == (2, 0)

    # Advance 20 minutes: Fast (15m) is due, Default (60m) is skipped.
    clock.advance(minutes=20)
    ok, failed, _ = fetch_stage(
        config=config, clock=clock, http=http, feed_parser=parser, repo=repo
    )
    assert (ok, failed) == (1, 0)

    # Advance another 45 minutes (total 65m since t0): both are due again.
    clock.advance(minutes=45)
    ok, failed, _ = fetch_stage(
        config=config, clock=clock, http=http, feed_parser=parser, repo=repo
    )
    assert (ok, failed) == (2, 0)


def test_manual_feed_skipped_on_schedule_and_fetched_on_force() -> None:
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    clock = FixedClock(t0)
    repo = FakeRepository()
    manual_url = "https://example.com/manual.xml"
    auto_url = "https://example.com/auto.xml"
    config = AppConfig(
        reader=ReaderConfig(refresh_interval_minutes=60),
        feeds=[
            FeedConfig(name="Manual", url=manual_url, refresh_interval_minutes=0),
            FeedConfig(name="Auto", url=auto_url, refresh_interval_minutes=15),
        ],
    )
    assert min_active_refresh_interval(config) == 15
    assert planned_next_run_at(t0, 0, t0) is None
    assert planned_next_run_at(t0, 15, t0) == t0 + timedelta(minutes=15)

    http = FakeHttpClient(
        responses={
            manual_url: HttpResponse(
                status_code=200, body=_minimal_rss("m1"), headers={}, final_url=manual_url
            ),
            auto_url: HttpResponse(
                status_code=200, body=_minimal_rss("a1"), headers={}, final_url=auto_url
            ),
        }
    )
    parser = FakeFeedParser()

    # Scheduled run skips manual feed (0m)
    ok, failed, _ = fetch_stage(
        config=config, clock=clock, http=http, feed_parser=parser, repo=repo, skip_manual=True
    )
    assert (ok, failed) == (1, 0)

    # Forced run fetches both
    ok, failed, _ = fetch_stage(
        config=config, clock=clock, http=http, feed_parser=parser, repo=repo, force=True
    )
    assert (ok, failed) == (2, 0)


def test_refresh_feed_respects_per_feed_processing_mode_and_bootstrap() -> None:
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    clock = FixedClock(t0)
    repo = FakeRepository()
    url = "https://example.com/comp.xml"
    rss_body = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>'
        b"<item><title>One</title><link>https://example.com/1</link><guid>1</guid>"
        b"<description>Body one</description></item>"
        b"<item><title>Two</title><link>https://example.com/2</link><guid>2</guid>"
        b"<description>Body two</description></item>"
        b"</channel></rss>"
    )
    feed_cfg = FeedConfig(
        name="Comp",
        url=url,
        processing_mode="compress",
        bootstrap_items=1,
        max_age_hours=24,
    )
    config = AppConfig(reader=ReaderConfig(on_demand_processing=True), feeds=[feed_cfg])
    http = FakeHttpClient(
        responses={url: HttpResponse(status_code=200, body=rss_body, headers={}, final_url=url)}
    )
    llm = FakeLLMProvider([ArticleCompressionOutput(tldr="Summary", key_points=["Point 1"])])

    updated_feed, ok, new_cnt, tokens = refresh_feed(
        feed_cfg,
        config=config,
        clock=clock,
        http=http,
        feed_parser=FeedparserParser(),
        extractor=FakeExtractor(),
        repo=repo,
        provider_resolver=lambda _p, _m: llm,
        force=True,
    )
    assert ok is True
    assert new_cnt == 2
    assert tokens > 0
    assert updated_feed.last_checked_at == t0
    arts = repo.list_articles_in_range(feed_id=updated_feed.id, include_ignored=True)
    pending = [a for a in arts if a.status == "pending"]
    ignored = [a for a in arts if a.status == "ignored"]
    assert len(pending) == 1
    assert len(ignored) == 1
    assert ignored[0].ignore_reason == "bootstrap"
    assert pending[0].extracted_text is not None
    assert pending[0].compressed_text is not None


def test_fetch_step_respects_schedule_and_per_feed_processing_mode() -> None:
    t0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    clock = FixedClock(t0)
    repo = FakeRepository()
    url = "https://example.com/step.xml"
    rss_body = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>'
        b"<item><title>One</title><link>https://example.com/1</link><guid>1</guid>"
        b"<description>Body one</description></item></channel></rss>"
    )
    feed_cfg = FeedConfig(name="Step", url=url, processing_mode="compress")
    config = AppConfig(reader=ReaderConfig(on_demand_processing=True), feeds=[feed_cfg])
    http = FakeHttpClient(
        responses={url: HttpResponse(status_code=200, body=rss_body, headers={}, final_url=url)}
    )
    llm = FakeLLMProvider([ArticleCompressionOutput(tldr="TLDR", key_points=["P1"])])
    container = build_app(
        config,
        overrides={
            "clock": clock,
            "http": http,
            "feed_parser": FeedparserParser(),
            "extractor": FakeExtractor(),
            "repository": repo,
            "scheduler": ManualScheduler(),
            "compress_provider_resolver": lambda _p, _m: llm,
        },
    )
    res = FetchStep().run(container, trigger="schedule")
    assert res.exit_code == 0
    arts = repo.list_articles_in_range()
    assert len(arts) == 1
    assert arts[0].compressed_text is not None

    stats = inspect_all_steps(container)
    assert len(stats) == 3
    ext_res = ExtractStep().run(container)
    assert ext_res.exit_code == 0
    comp_res = CompressStep().run(container)
    assert comp_res.exit_code == 0

    # Non-forced refresh_feed skips when interval has not elapsed
    _uf, ok2, new2, _tok2 = refresh_feed(
        feed_cfg,
        config=config,
        clock=clock,
        http=http,
        feed_parser=FeedparserParser(),
        extractor=FakeExtractor(),
        repo=repo,
        force=False,
    )
    assert ok2 is True
    assert new2 == 0
