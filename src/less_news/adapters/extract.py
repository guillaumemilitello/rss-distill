"""Tiered content extractor and extraction strategies."""

import trafilatura
from bs4 import BeautifulSoup

from less_news.domain import Extraction, FeedEntry
from less_news.ports import ExtractionStrategy, HttpClient, HttpError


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
        return Extraction(text=text.strip(), method=self.name)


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
        return Extraction(text=text, method=self.name) if text else None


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
                )
        fallback = _clean_html_text(entry.summary) or entry.title
        return Extraction(text=fallback[: self._max_chars], method="rss_summary")
