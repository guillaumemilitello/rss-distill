"""Unit tests for extraction strategies and TieredExtractor."""

from rss_distill.adapters.extract import (
    Bs4Strategy,
    RssContentStrategy,
    RssSummaryStrategy,
    TieredExtractor,
    TrafilaturaStrategy,
)
from rss_distill.domain import FeedEntry, HttpResponse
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


def test_bs4_strategy_extracts_og_image() -> None:
    html = b"""<html><head><meta property="og:image" content="/og.png"></head>
    <body><article><p>Body text here</p></article></body></html>"""
    entry = FeedEntry(guid="1", url="https://example.com/post", title="Title")
    http = FakeHttpClient(
        {
            "https://example.com/post": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=html,
                final_url="https://example.com/post",
            )
        }
    )
    res = Bs4Strategy().try_extract(entry, http)
    assert res is not None
    assert res.image_url == "https://example.com/og.png"

    html_img = b"""<html><body><article><img src="https://example.com/in-body.jpg"><p>Text</p></article></body></html>"""
    http2 = FakeHttpClient(
        {
            "https://example.com/post": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=html_img,
                final_url="https://example.com/post",
            )
        }
    )
    res2 = Bs4Strategy().try_extract(entry, http2)
    assert res2 is not None
    assert res2.image_url == "https://example.com/in-body.jpg"

    html_link = b"""<html><head><link rel="image_src" href="https://example.com/link.png"></head>
    <body><article><img src="data:image/png;base64,AAA"><p>Text</p></article></body></html>"""
    http3 = FakeHttpClient(
        {
            "https://example.com/post": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=html_link,
                final_url="https://example.com/post",
            )
        }
    )
    res3 = Bs4Strategy().try_extract(entry, http3)
    assert res3 is not None
    assert res3.image_url == "https://example.com/link.png"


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


def test_extraction_preserves_headings_and_lists() -> None:
    listicle_html = b"""
    <html><body><article>
      <h1>Top 3 Tips</h1>
      <p>Here is a quick intro paragraph with enough content to extract properly.</p>
      <h2>1. First Tip</h2>
      <ul><li>Alpha</li><li>Beta</li></ul>
      <ol><li>Step one</li><li>Step two</li></ol>
      <blockquote>A memorable quote.</blockquote>
    </article></body></html>
    """
    entry = FeedEntry(
        guid="list-1",
        url="https://example.com/list",
        title="Top 3 Tips",
        content=listicle_html.decode("utf-8"),
    )
    rss_res = RssContentStrategy().try_extract(entry, FakeHttpClient())
    assert rss_res is not None
    assert "# Top 3 Tips" in rss_res.text
    assert "## 1. First Tip" in rss_res.text
    assert "- Alpha\n- Beta" in rss_res.text
    assert "1. Step one\n2. Step two" in rss_res.text
    assert "> A memorable quote." in rss_res.text

    http = FakeHttpClient(
        {
            "https://example.com/list": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=listicle_html,
                final_url="https://example.com/list",
            )
        }
    )
    bs4_res = Bs4Strategy().try_extract(entry, http)
    assert bs4_res is not None
    assert "## 1. First Tip" in bs4_res.text
    assert "- Alpha" in bs4_res.text
    assert "1. Step one" in bs4_res.text

    traf_res = TrafilaturaStrategy().try_extract(entry, http)
    assert traf_res is not None
    assert "## 1. First Tip" in traf_res.text
    assert "- Alpha" in traf_res.text
