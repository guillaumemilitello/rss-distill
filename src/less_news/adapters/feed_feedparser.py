"""FeedparserParser adapter implementing the FeedParser port."""

import time
from datetime import UTC, datetime
from typing import Any

import feedparser

from less_news.domain import FeedEntry, ParsedFeed
from less_news.ports import FeedParseError


def _parse_struct_time(st: Any) -> datetime | None:
    if isinstance(st, time.struct_time):
        return datetime(st[0], st[1], st[2], st[3], st[4], st[5], tzinfo=UTC)
    return None


class FeedparserParser:
    """FeedParser implementation backed by feedparser."""

    def parse(self, body: bytes, base_url: str) -> ParsedFeed:
        """Parse raw RSS/Atom bytes into a ParsedFeed."""
        parsed = feedparser.parse(body)
        if parsed.bozo and not parsed.entries:
            raise FeedParseError(f"Malformed feed from {base_url}: {parsed.bozo_exception}")

        feed_title = str(parsed.feed.get("title") or base_url)
        entries: list[FeedEntry] = []
        for raw in parsed.entries:
            url = str(raw.get("link") or "")
            guid = str(raw.get("id") or url)
            title = str(raw.get("title") or "")
            summary = str(raw.get("summary") or "")
            content = ""
            raw_content = raw.get("content")
            if isinstance(raw_content, list) and raw_content:
                content = str(raw_content[0].get("value") or "")
            published_at = _parse_struct_time(
                raw.get("published_parsed") or raw.get("updated_parsed")
            )
            entries.append(
                FeedEntry(
                    guid=guid,
                    url=url,
                    title=title,
                    summary=summary,
                    content=content,
                    published_at=published_at,
                )
            )
        return ParsedFeed(title=feed_title, entries=entries)
