"""Contract tests for the Deduplicator port."""

from datetime import UTC, datetime

import pytest

from rss_distill.core.dedupe import ShingleDeduplicator
from rss_distill.domain import Article, DedupeResult
from rss_distill.ports import Deduplicator
from tests.fakes import NoopDeduplicator


class DeduplicatorContract:
    """Base contract every Deduplicator implementation must satisfy."""

    @pytest.fixture
    def deduplicator(self) -> Deduplicator:
        raise NotImplementedError

    def test_dedupe_returns_dedupe_result(self, deduplicator: Deduplicator) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        candidate = Article(
            id=1,
            feed_id=1,
            guid="g1",
            canonical_url="https://example.com/1",
            url_hash="h1",
            title="Test",
            discovered_at=now,
        )
        result = deduplicator.dedupe([candidate], [])
        assert isinstance(result, DedupeResult)


class TestNoopDeduplicator(DeduplicatorContract):
    @pytest.fixture
    def deduplicator(self) -> Deduplicator:
        return NoopDeduplicator()


class TestShingleDeduplicator(DeduplicatorContract):
    @pytest.fixture
    def deduplicator(self) -> Deduplicator:
        return ShingleDeduplicator()
