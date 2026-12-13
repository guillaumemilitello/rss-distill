"""FeedparserParser adapter implementing the FeedParser port."""

import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
from bs4 import BeautifulSoup

from rss_distill.core.images import dedupe_image_candidates
from rss_distill.domain import FeedEntry, ImageCandidate, ParsedFeed
from rss_distill.ports import FeedParseError


def _parse_struct_time(st: Any) -> datetime | None:
    if isinstance(st, time.struct_time):
        return datetime(st[0], st[1], st[2], st[3], st[4], st[5], tzinfo=UTC)
    return None


def _normalize_image_url(candidate: str | None, base_url: str) -> str | None:
    if not candidate:
        return None
    cleaned = candidate.strip()
    if not cleaned or cleaned.startswith("data:"):
        return None
    resolved = urljoin(base_url, cleaned)
    parsed = urlparse(resolved)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return resolved


def _normalize_entry_url(raw_url: str | None, base_url: str) -> str:
    if not raw_url:
        return ""
    cleaned = raw_url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return ""
    resolved = urljoin(base_url, cleaned)
    parsed = urlparse(resolved)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return ""
    return resolved


def _is_tiny_img_attr(tag: Any, *, min_dim: int = 80) -> bool:
    for attr in ("width", "height"):
        raw = tag.get(attr)
        if isinstance(raw, str) and raw.strip().isdigit() and int(raw.strip()) < min_dim:
            return True
    return False


def _extract_entry_images(
    raw: Any,
    base_url: str,
    content: str,
    summary: str,
) -> list[ImageCandidate]:
    candidates: list[ImageCandidate] = []

    for media in raw.get("media_content") or ():
        if not isinstance(media, dict):
            continue
        m_type = str(media.get("type") or "").lower()
        medium = str(media.get("medium") or "").lower()
        if (medium == "image" or m_type.startswith("image/") or (not m_type and not medium)) and (
            url := _normalize_image_url(str(media.get("url") or ""), base_url)
        ):
            candidates.append(ImageCandidate(url=url))

    for thumb in raw.get("media_thumbnail") or ():
        if isinstance(thumb, dict) and (
            url := _normalize_image_url(str(thumb.get("url") or ""), base_url)
        ):
            candidates.append(ImageCandidate(url=url))

    for enc in raw.get("enclosures") or ():
        if (
            isinstance(enc, dict)
            and str(enc.get("type") or "").lower().startswith("image/")
            and (
                url := _normalize_image_url(str(enc.get("href") or enc.get("url") or ""), base_url)
            )
        ):
            candidates.append(ImageCandidate(url=url))

    for link in raw.get("links") or ():
        if (
            isinstance(link, dict)
            and str(link.get("type") or "").lower().startswith("image/")
            and (url := _normalize_image_url(str(link.get("href") or ""), base_url))
        ):
            candidates.append(ImageCandidate(url=url))

    for html_blob in (content, summary):
        if not html_blob or "<img" not in html_blob.lower():
            continue
        soup = BeautifulSoup(html_blob, "html.parser")
        for img in soup.find_all("img"):
            if _is_tiny_img_attr(img):
                continue
            raw_src = img.get("src") or img.get("data-src") or img.get("data-lazy-src")
            if isinstance(raw_src, str) and (url := _normalize_image_url(raw_src, base_url)):
                alt = img.get("alt")
                alt_text = alt.strip() if isinstance(alt, str) else ""
                candidates.append(ImageCandidate(url=url, alt=alt_text))

    return dedupe_image_candidates(candidates, max_count=20)


def _extract_feed_icon_url(raw_feed: Any, base_url: str) -> str | None:
    if not isinstance(raw_feed, dict):
        return None
    for key in ("icon", "logo"):
        val = raw_feed.get(key)
        if isinstance(val, str) and (url := _normalize_image_url(val, base_url)):
            return url
    image = raw_feed.get("image")
    if isinstance(image, dict) and (
        url := _normalize_image_url(str(image.get("href") or image.get("url") or ""), base_url)
    ):
        return url
    return None


class FeedparserParser:
    """FeedParser implementation backed by feedparser."""

    def parse(self, body: bytes, base_url: str) -> ParsedFeed:
        """Parse raw RSS/Atom bytes into a ParsedFeed."""
        parsed = feedparser.parse(body)
        if parsed.bozo and not parsed.entries:
            raise FeedParseError(f"Malformed feed from {base_url}: {parsed.bozo_exception}")

        feed_title = str(parsed.feed.get("title") or base_url)
        site_url = _normalize_image_url(str(parsed.feed.get("link") or ""), base_url)
        icon_url = _extract_feed_icon_url(parsed.feed, base_url)
        entries: list[FeedEntry] = []
        for raw in parsed.entries:
            url = _normalize_entry_url(str(raw.get("link") or ""), base_url)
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
            image_urls = _extract_entry_images(raw, base_url, content, summary)
            image_url = image_urls[0].url if image_urls else None
            entries.append(
                FeedEntry(
                    guid=guid,
                    url=url,
                    title=title,
                    summary=summary,
                    content=content,
                    image_url=image_url,
                    image_urls=image_urls,
                    published_at=published_at,
                )
            )
        return ParsedFeed(
            title=feed_title,
            entries=entries,
            icon_url=icon_url,
            site_url=site_url,
        )
