"""Tiered content extractor and extraction strategies."""

import re
from typing import Any
from urllib.parse import urljoin, urlparse

import trafilatura
from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

from rss_distill.core.images import dedupe_image_candidates
from rss_distill.domain import Extraction, FeedEntry, ImageCandidate
from rss_distill.ports import ExtractionStrategy, HttpClient, HttpError

_HSPACE_RE = re.compile(r"[ \t\f\v]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCK_TAGS = frozenset({"p", "div", "section", "article", "tr", "pre", "figure"})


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


def _is_tiny_img_attr(tag: Any, *, min_dim: int = 80) -> bool:
    for attr in ("width", "height"):
        raw = tag.get(attr)
        if isinstance(raw, str) and raw.strip().isdigit() and int(raw.strip()) < min_dim:
            return True
    return False


def _extract_html_fragment_images(html: str, base_url: str) -> list[ImageCandidate]:
    if not html or "<img" not in html.lower():
        return []
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[ImageCandidate] = []
    for img in soup.find_all("img"):
        if _is_tiny_img_attr(img):
            continue
        raw_src = img.get("src") or img.get("data-src") or img.get("data-lazy-src")
        if isinstance(raw_src, str) and (url := _normalize_image_url(raw_src, base_url)):
            alt = img.get("alt")
            alt_text = alt.strip() if isinstance(alt, str) else ""
            candidates.append(ImageCandidate(url=url, alt=alt_text))
    return dedupe_image_candidates(candidates, max_count=20)


def _extract_html_images(html: str, base_url: str) -> list[ImageCandidate]:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[ImageCandidate] = []
    meta_selectors: tuple[tuple[str, str, str], ...] = (
        ("meta", "property", "og:image"),
        ("meta", "property", "og:image:secure_url"),
        ("meta", "name", "twitter:image"),
        ("meta", "name", "twitter:image:src"),
    )
    for tag_name, attr_key, attr_val in meta_selectors:
        tag = soup.find(tag_name, attrs={attr_key: attr_val})
        if tag is not None:
            content = tag.get("content")
            if isinstance(content, str) and (url := _normalize_image_url(content, base_url)):
                candidates.append(ImageCandidate(url=url))

    link_tag = soup.find("link", attrs={"rel": "image_src"})
    if link_tag is not None:
        href = link_tag.get("href")
        if isinstance(href, str) and (url := _normalize_image_url(href, base_url)):
            candidates.append(ImageCandidate(url=url))

    container = soup.find("article") or soup.find("main") or soup.body
    if container is not None:
        for noise_tag in container(["nav", "header", "footer", "aside"]):
            noise_tag.decompose()
        for img in container.find_all("img"):
            if _is_tiny_img_attr(img):
                continue
            raw_src = img.get("src") or img.get("data-src") or img.get("data-lazy-src")
            if isinstance(raw_src, str) and (url := _normalize_image_url(raw_src, base_url)):
                alt = img.get("alt")
                alt_text = alt.strip() if isinstance(alt, str) else ""
                candidates.append(ImageCandidate(url=url, alt=alt_text))
    return dedupe_image_candidates(candidates, max_count=20)


def _render_html_node(node: Any) -> str:
    if isinstance(node, NavigableString):
        return _HSPACE_RE.sub(" ", str(node).replace("\r", "").replace("\n", " "))
    if not isinstance(node, Tag):
        return ""
    tag = (node.name or "").lower()
    if tag == "br":
        return "\n"
    if tag in _HEADING_TAGS:
        level = int(tag[1])
        text = " ".join("".join(_render_html_node(c) for c in node.children).split())
        return f"\n\n{'#' * level} {text}\n\n" if text else ""
    if tag in {"ul", "ol"}:
        items: list[str] = []
        idx = 1
        for child in node.children:
            if isinstance(child, Tag) and (child.name or "").lower() == "li":
                item_text = " ".join("".join(_render_html_node(c) for c in child.children).split())
                if item_text:
                    prefix = f"{idx}." if tag == "ol" else "-"
                    items.append(f"{prefix} {item_text}")
                    idx += 1
        return f"\n\n{'\n'.join(items)}\n\n" if items else ""
    if tag == "blockquote":
        inner = _normalize_block_text("".join(_render_html_node(c) for c in node.children))
        if not inner:
            return ""
        quoted = "\n".join(f"> {line}" if line else ">" for line in inner.splitlines())
        return f"\n\n{quoted}\n\n"
    if tag == "li":
        item_text = " ".join("".join(_render_html_node(c) for c in node.children).split())
        return f"\n- {item_text}\n" if item_text else ""
    rendered = "".join(_render_html_node(c) for c in node.children)
    if tag in _BLOCK_TAGS:
        return f"\n\n{rendered}\n\n"
    return rendered


def _normalize_block_text(text: str) -> str:
    lines = [_HSPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()


def _clean_html_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    return _normalize_block_text(_render_html_node(soup))


class RssContentStrategy:
    """Extracts text from the feed entry's embedded content."""

    name: str = "rss_content"

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None:
        """Extract text from entry.content if present."""
        if not entry.content.strip():
            return None
        text = _clean_html_text(entry.content)
        if not text:
            return None
        image_urls = _extract_html_fragment_images(entry.content, entry.url or "")
        return Extraction(
            text=text,
            method=self.name,
            image_url=image_urls[0].url if image_urls else None,
            image_urls=image_urls,
        )


class TrafilaturaStrategy:
    """Fetches article HTML and extracts main content using trafilatura."""

    name: str = "trafilatura"

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None:
        """Fetch entry.url and extract text with trafilatura."""
        if not entry.url:
            return None
        try:
            resp = http.get(entry.url)
        except HttpError:
            return None
        if resp.status_code >= 400:
            return None
        html = resp.body.decode("utf-8", errors="replace")
        text = trafilatura.extract(html, output_format="markdown")
        if not text:
            return None
        image_urls = _extract_html_images(html, resp.final_url or entry.url)
        return Extraction(
            text=text.strip(),
            method=self.name,
            image_url=image_urls[0].url if image_urls else None,
            image_urls=image_urls,
        )


class Bs4Strategy:
    """Fetches article HTML and extracts text using BeautifulSoup."""

    name: str = "bs4"

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None:
        """Fetch entry.url and extract text from article/main/body."""
        if not entry.url:
            return None
        try:
            resp = http.get(entry.url)
        except HttpError:
            return None
        if resp.status_code >= 400:
            return None
        html = resp.body.decode("utf-8", errors="replace")
        image_urls = _extract_html_images(html, resp.final_url or entry.url)
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        container = soup.find("article") or soup.find("main") or soup.body or soup
        text = _normalize_block_text(_render_html_node(container))
        if not text:
            return None
        return Extraction(
            text=text,
            method=self.name,
            image_url=image_urls[0].url if image_urls else None,
            image_urls=image_urls,
        )


class RssSummaryStrategy:
    """Fallback strategy using the feed entry's summary or title."""

    name: str = "rss_summary"

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None:
        """Extract text from entry.summary or entry.title."""
        raw = entry.summary or entry.title
        text = _clean_html_text(raw) if raw else ""
        image_urls = _extract_html_fragment_images(raw, entry.url or "") if raw else []
        return Extraction(
            text=text or entry.title,
            method=self.name,
            image_url=image_urls[0].url if image_urls else None,
            image_urls=image_urls,
        )


class TieredExtractor:
    """Runs configured ExtractionStrategy instances in order."""

    def __init__(
        self,
        strategies: list[ExtractionStrategy],
        *,
        min_words: int = 120,
        max_chars: int = 12000,
    ) -> None:
        self._strategies = strategies
        self._min_words = min_words
        self._max_chars = max_chars

    @staticmethod
    def _merge_images(
        primary: list[ImageCandidate],
        secondary: list[ImageCandidate],
        fallback_url: str | None,
    ) -> list[ImageCandidate]:
        combined = list(primary) + list(secondary)
        if fallback_url:
            combined.append(ImageCandidate(url=fallback_url))
        return dedupe_image_candidates(combined, max_count=20)

    def extract(self, entry: FeedEntry, http: HttpClient) -> Extraction:
        """Return the first extraction meeting min_words (or rss_summary without minimum)."""
        for strategy in self._strategies:
            result = strategy.try_extract(entry, http)
            if result is None:
                continue
            if strategy.name == "rss_summary" or len(result.text.split()) >= self._min_words:
                merged = self._merge_images(
                    result.image_urls,
                    entry.image_urls,
                    result.image_url or entry.image_url,
                )
                return Extraction(
                    text=result.text[: self._max_chars],
                    method=result.method,
                    image_url=merged[0].url if merged else None,
                    image_urls=merged,
                )
        fallback = _clean_html_text(entry.summary) or entry.title
        merged = self._merge_images([], entry.image_urls, entry.image_url)
        return Extraction(
            text=fallback[: self._max_chars],
            method="rss_summary",
            image_url=merged[0].url if merged else None,
            image_urls=merged,
        )
