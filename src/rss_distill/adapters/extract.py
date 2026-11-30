"""Tiered content extractor and extraction strategies."""

from urllib.parse import urljoin, urlparse

import trafilatura
from bs4 import BeautifulSoup

from rss_distill.domain import Extraction, FeedEntry
from rss_distill.ports import ExtractionStrategy, HttpClient, HttpError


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


def _extract_html_image_url(html: str, base_url: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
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
                return url

    link_tag = soup.find("link", attrs={"rel": "image_src"})
    if link_tag is not None:
        href = link_tag.get("href")
        if isinstance(href, str) and (url := _normalize_image_url(href, base_url)):
            return url

    container = soup.find("article") or soup.find("main") or soup.body
    if container is not None:
        for img in container.find_all("img"):
            src = img.get("src")
            if isinstance(src, str) and (url := _normalize_image_url(src, base_url)):
                return url
    return None


def _clean_html_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    return " ".join(soup.get_text(" ", strip=True).split())


class RssContentStrategy:
    """Extracts text from the feed entry's embedded content."""

    name: str = "rss_content"

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None:
        """Extract text from entry.content if present."""
        if not entry.content.strip():
            return None
        text = _clean_html_text(entry.content)
        return Extraction(text=text, method=self.name) if text else None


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
        text = trafilatura.extract(html)
        if not text:
            return None
        image_url = _extract_html_image_url(html, resp.final_url or entry.url)
        return Extraction(text=text.strip(), method=self.name, image_url=image_url)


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
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        container = soup.find("article") or soup.find("main") or soup.body or soup
        text = " ".join(container.get_text(" ", strip=True).split())
        if not text:
            return None
        image_url = _extract_html_image_url(html, resp.final_url or entry.url)
        return Extraction(text=text, method=self.name, image_url=image_url)


class RssSummaryStrategy:
    """Fallback strategy using the feed entry's summary or title."""

    name: str = "rss_summary"

    def try_extract(self, entry: FeedEntry, http: HttpClient) -> Extraction | None:
        """Extract text from entry.summary or entry.title."""
        raw = entry.summary or entry.title
        text = _clean_html_text(raw) if raw else ""
        return Extraction(text=text or entry.title, method=self.name)


class TieredExtractor:
    """Runs configured ExtractionStrategy instances in order."""

    def __init__(
        self,
        strategies: list[ExtractionStrategy],
        *,
        min_words: int = 120,
        max_chars: int = 6000,
    ) -> None:
        self._strategies = strategies
        self._min_words = min_words
        self._max_chars = max_chars

    def extract(self, entry: FeedEntry, http: HttpClient) -> Extraction:
        """Return the first extraction meeting min_words (or rss_summary without minimum)."""
        for strategy in self._strategies:
            result = strategy.try_extract(entry, http)
            if result is None:
                continue
            if strategy.name == "rss_summary" or len(result.text.split()) >= self._min_words:
                return Extraction(
                    text=result.text[: self._max_chars],
                    method=result.method,
                    image_url=result.image_url or entry.image_url,
                )
        fallback = _clean_html_text(entry.summary) or entry.title
        return Extraction(
            text=fallback[: self._max_chars],
            method="rss_summary",
            image_url=entry.image_url,
        )
