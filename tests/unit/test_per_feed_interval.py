"""Tests for per-feed refresh_interval_minutes with default fallback."""

from datetime import UTC, datetime

from rss_distill.config import AppConfig, FeedConfig, ReaderConfig
from rss_distill.domain import HttpResponse
from rss_distill.pipeline import fetch_stage
from tests.fakes import FakeFeedParser, FakeHttpClient, FakeRepository, FixedClock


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
