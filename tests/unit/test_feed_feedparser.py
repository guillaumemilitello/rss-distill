"""Unit tests for FeedparserParser."""

import pytest

from rss_distill.adapters.feed_feedparser import FeedparserParser
from rss_distill.ports import FeedParseError

_RSS_20 = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
<channel>
  <title>Example RSS</title>
  <link>https://example.com</link>
  <item>
    <title>First Post</title>
    <link>https://example.com/1</link>
    <guid>guid-1</guid>
    <description>Short summary</description>
    <pubDate>Mon, 01 Jan 2026 12:00:00 GMT</pubDate>
  </item>
</channel>
</rss>"""

_ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example Atom</title>
  <entry>
    <title>Atom Entry</title>
    <link href="https://example.com/atom-1"/>
    <id>urn:uuid:1234</id>
    <updated>2026-01-02T10:00:00Z</updated>
    <summary>Atom summary</summary>
    <content type="html">&lt;p&gt;Full atom content&lt;/p&gt;</content>
  </entry>
</feed>"""


def test_parse_rss_20() -> None:
    parsed = FeedparserParser().parse(_RSS_20, "https://example.com/rss")
    assert parsed.title == "Example RSS"
    assert len(parsed.entries) == 1
    e = parsed.entries[0]
    assert e.guid == "guid-1"
    assert e.url == "https://example.com/1"
    assert e.title == "First Post"
    assert e.summary == "Short summary"
    assert e.published_at is not None


def test_parse_atom() -> None:
    parsed = FeedparserParser().parse(_ATOM, "https://example.com/atom")
    assert parsed.title == "Example Atom"
    assert len(parsed.entries) == 1
    e = parsed.entries[0]
    assert e.guid == "urn:uuid:1234"
    assert "Full atom content" in e.content
    assert e.published_at is not None


def test_parse_malformed_raises_feed_parse_error() -> None:
    with pytest.raises(FeedParseError, match="Malformed feed"):
        FeedparserParser().parse(b"<not-valid-xml", "https://example.com/bad")


def test_parse_extracts_entry_images() -> None:
    rss = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel>
    <title>Images Feed</title>
    <item>
      <title>Media Content</title>
      <link>https://example.com/1</link>
      <guid>g1</guid>
      <media:content url="/img/hero.jpg" medium="image" />
    </item>
    <item>
      <title>Enclosure</title>
      <link>https://example.com/2</link>
      <guid>g2</guid>
      <enclosure url="https://example.com/enc.png" type="image/png" length="123" />
    </item>
    <item>
      <title>Summary Img</title>
      <link>https://example.com/3</link>
      <guid>g3</guid>
      <description>&lt;img src="https://example.com/sum.webp" /&gt; Hello</description>
    </item>
  </channel>
</rss>"""
    parsed = FeedparserParser().parse(rss, "https://example.com/feed.xml")
    assert [e.image_url for e in parsed.entries] == [
        "https://example.com/img/hero.jpg",
        "https://example.com/enc.png",
        "https://example.com/sum.webp",
    ]
