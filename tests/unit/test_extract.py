"""Unit tests for extraction strategies and TieredExtractor."""

from less_news.adapters.extract import (
    Bs4Strategy,
    RssContentStrategy,
    RssSummaryStrategy,
    TieredExtractor,
    TrafilaturaStrategy,
)
from less_news.domain import FeedEntry, HttpResponse
from tests.fakes import FakeHttpClient

_ARTICLE_HTML = b"""
<html>
  <head><title>Article</title></head>
  <body>
    <nav>Menu items</nav>
    <article>
      <h1>Main Headline</h1>
      <p>This is a detailed article body with enough words to be extracted cleanly.</p>
      <p>Second paragraph adds more context about the news story for testing.</p>
    </article>
    <footer>Copyright</footer>
  </body>
</html>
"""


def test_rss_content_strategy() -> None:
    entry = FeedEntry(
        guid="1",
        url="https://example.com/1",
        title="Title",
        content="<p>Hello <b>world</b></p><script>bad()</script>",
    )
    res = RssContentStrategy().try_extract(entry, FakeHttpClient())
    assert res is not None
    assert res.method == "rss_content"
    assert res.text == "Hello world"


def test_trafilatura_strategy() -> None:
    entry = FeedEntry(guid="1", url="https://example.com/1", title="Title")
    http = FakeHttpClient(
        {
            "https://example.com/1": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=_ARTICLE_HTML,
                final_url="https://example.com/1",
            )
        }
    )
    res = TrafilaturaStrategy().try_extract(entry, http)
    assert res is not None
    assert res.method == "trafilatura"
    assert "detailed article body" in res.text


def test_bs4_strategy_strips_nav_and_footer() -> None:
    entry = FeedEntry(guid="1", url="https://example.com/1", title="Title")
    http = FakeHttpClient(
        {
            "https://example.com/1": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=_ARTICLE_HTML,
                final_url="https://example.com/1",
            )
        }
    )
    res = Bs4Strategy().try_extract(entry, http)
    assert res is not None
    assert res.method == "bs4"
    assert "Main Headline" in res.text
    assert "Menu items" not in res.text
    assert "Copyright" not in res.text


def test_rss_summary_strategy() -> None:
    entry = FeedEntry(
        guid="1",
        url="https://example.com/1",
        title="Title",
        summary="<p>Short summary</p>",
    )
    res = RssSummaryStrategy().try_extract(entry, FakeHttpClient())
    assert res is not None
    assert res.method == "rss_summary"
    assert res.text == "Short summary"


def test_tiered_extractor_respects_order_min_words_and_max_chars() -> None:
    entry = FeedEntry(
        guid="1",
        url="https://example.com/1",
        title="Title",
        summary="Fallback summary",
        content="<p>Too short</p>",
    )
    http = FakeHttpClient(
        {
            "https://example.com/1": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=_ARTICLE_HTML,
                final_url="https://example.com/1",
            )
        }
    )
    extractor = TieredExtractor(
        [RssContentStrategy(), Bs4Strategy(), RssSummaryStrategy()],
        min_words=10,
        max_chars=50,
    )
    res = extractor.extract(entry, http)
    assert res.method == "bs4"
    assert len(res.text) <= 50
