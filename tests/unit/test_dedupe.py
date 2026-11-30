"""Unit tests for ShingleDeduplicator."""

from datetime import UTC, datetime

from rss_distill.core.dedupe import ShingleDeduplicator
from rss_distill.domain import Article


def _art(art_id: int, title: str) -> Article:
    return Article(
        id=art_id,
        feed_id=1,
        guid=f"g{art_id}",
        canonical_url=f"https://example.com/{art_id}",
        url_hash=f"h{art_id}",
        title=title,
        discovered_at=datetime(2026, 1, 10, 12, 0, tzinfo=UTC),
    )


def test_shingle_deduplicator_groups_and_repeats() -> None:
    deduper = ShingleDeduplicator(threshold=0.6)
    recent = [_art(10, "OpenAI releases new reasoning model today")]
    candidates = [
        _art(1, "OpenAI releases new reasoning model today"),
        _art(2, "Python 3.13 introduces free-threaded mode"),
        _art(3, "Python 3.13 introduces free-threaded mode in beta"),
        _art(4, "Completely unrelated space telescope discovery"),
    ]
    res = deduper.dedupe(candidates, recent)
    assert res.repeat_ids == [1]
    assert [2, 3] in res.groups
    assert [4] in res.groups
