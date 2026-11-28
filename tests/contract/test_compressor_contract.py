"""Contract tests for the Compressor port."""

from datetime import UTC, datetime

import pytest

from less_news.core.compression import PassthroughCompressor
from less_news.domain import Article, CompressionContext, CompressionResult
from less_news.ports import Compressor
from tests.fakes import FakeCompressor


class CompressorContract:
    """Base contract every Compressor implementation must satisfy."""

    @pytest.fixture
    def compressor(self) -> Compressor:
        raise NotImplementedError

    def test_compress_returns_compression_result(self, compressor: Compressor) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        article = Article(
            id=1,
            feed_id=1,
            guid="g1",
            canonical_url="https://example.com/1",
            url_hash="h1",
            title="Test",
            summary="Summary",
            discovered_at=now,
        )
        result = compressor.compress([article], CompressionContext())
        assert isinstance(result, CompressionResult)


class TestFakeCompressor(CompressorContract):
    @pytest.fixture
    def compressor(self) -> Compressor:
        return FakeCompressor()


class TestPassthroughCompressor(CompressorContract):
    @pytest.fixture
    def compressor(self) -> Compressor:
        return PassthroughCompressor()
