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


def test_parse_extracts_feed_icon_and_site_url() -> None:
    rss = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
  <channel>
    <title>RSS With Icon</title>
    <link>https://site.example.com/news</link>
    <image>
      <url>/assets/feed-logo.png</url>
      <title>RSS With Icon</title>
      <link>https://site.example.com</link>
    </image>
    <item>
      <title>Post</title>
      <link>https://site.example.com/1</link>
      <guid>g1</guid>
    </item>
  </channel>
</rss>"""
    parsed_rss = FeedparserParser().parse(rss, "https://feeds.example.com/rss.xml")
    assert parsed_rss.site_url == "https://site.example.com/news"
    assert parsed_rss.icon_url == "https://feeds.example.com/assets/feed-logo.png"

    atom = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom With Icon</title>
  <link href="https://atom.example.com/" rel="alternate"/>
  <icon>https://atom.example.com/icon.png</icon>
  <entry>
    <title>Entry</title>
    <link href="https://atom.example.com/1"/>
    <id>urn:1</id>
  </entry>
</feed>"""
    parsed_atom = FeedparserParser().parse(atom, "https://atom.example.com/atom.xml")
    assert parsed_atom.site_url == "https://atom.example.com/"
    assert parsed_atom.icon_url == "https://atom.example.com/icon.png"


def test_parse_drops_unsafe_entry_link_schemes() -> None:
    rss = b"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
  <channel>
    <title>XSS Feed</title>
    <item>
      <title>Bad Link</title>
      <link>javascript:alert(1)</link>
      <guid>bad-1</guid>
    </item>
    <item>
      <title>Relative Link</title>
      <link>/posts/hello</link>
      <guid>good-1</guid>
    </item>
  </channel>
</rss>"""
    parsed = FeedparserParser().parse(rss, "https://example.com/feed.xml")
    assert len(parsed.entries) == 2
    assert parsed.entries[0].url == ""
    assert parsed.entries[1].url == "https://example.com/posts/hello"
