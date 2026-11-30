"""Contract tests for the ContentExtractor port."""

import pytest

from rss_distill.adapters.extract import RssSummaryStrategy, TieredExtractor
from rss_distill.domain import Extraction, FeedEntry
from rss_distill.ports import ContentExtractor
from tests.fakes import FakeExtractor, FakeHttpClient


class ContentExtractorContract:
    """Base contract every ContentExtractor implementation must satisfy."""

    @pytest.fixture
    def extractor(self) -> ContentExtractor:
        raise NotImplementedError

    def test_extract_returns_extraction(self, extractor: ContentExtractor) -> None:
        entry = FeedEntry(
            guid="1",
            url="https://example.com/1",
            title="Test Article",
            summary="Summary text",
        )
        result = extractor.extract(entry, FakeHttpClient())
        assert isinstance(result, Extraction)
        assert len(result.text) > 0


class TestFakeExtractor(ContentExtractorContract):
    @pytest.fixture
    def extractor(self) -> ContentExtractor:
        return FakeExtractor()


class TestTieredExtractor(ContentExtractorContract):
    @pytest.fixture
    def extractor(self) -> ContentExtractor:
        return TieredExtractor([RssSummaryStrategy()], min_words=1)
