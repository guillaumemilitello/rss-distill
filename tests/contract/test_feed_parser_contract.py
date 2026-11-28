"""Contract tests for the FeedParser port."""

import pytest

from less_news.adapters.feed_feedparser import FeedparserParser
from less_news.domain import ParsedFeed
from less_news.ports import FeedParser
from tests.fakes import FakeFeedParser


class FeedParserContract:
    """Base contract every FeedParser implementation must satisfy."""

    @pytest.fixture
    def parser(self) -> FeedParser:
        raise NotImplementedError

    def test_parse_returns_parsed_feed(self, parser: FeedParser) -> None:
        result = parser.parse(b"<rss></rss>", "https://example.com/feed.xml")
        assert isinstance(result, ParsedFeed)


class TestFakeFeedParser(FeedParserContract):
    @pytest.fixture
    def parser(self) -> FeedParser:
        return FakeFeedParser()


class TestFeedparserParser(FeedParserContract):
    @pytest.fixture
    def parser(self) -> FeedParser:
        return FeedparserParser()
