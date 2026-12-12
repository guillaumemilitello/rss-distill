"""Pure image validation, filtering, deduplication, and fetching helpers."""

import logging
import re
from collections.abc import Sequence
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from rss_distill.domain import (
    ArticleImageMeta,
    HttpResponse,
    ImageCandidate,
    ProcessedImage,
)
from rss_distill.ports import HttpClient, HttpError

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_TYPES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "image/avif",
    }
)

_NOISE_URL_RE = re.compile(
    r"(?:1x1|spacer|blank|pixel|beacon|tracker|tracking|analytics|adservice|"
    r"doubleclick|feedburner|feeds\.feedburner|gravatar\.com/avatar|"
    r"favicon|apple-touch-icon|sprite|emoji|smiley|badge|share-button)",
    re.IGNORECASE,
)

_NOISE_EXT_RE = re.compile(r"\.(?:svg|ico)(?:$|[?#])", re.IGNORECASE)

_RESIZE_QUERY_PARAMS = frozenset(
    {
        "w",
        "width",
        "h",
        "height",
        "q",
        "quality",
        "fit",
        "crop",
        "auto",
        "fm",
        "format",
        "resize",
        "dpr",
        "s",
        "sz",
        "size",
        "ixlib",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
    }
)


def sniff_image_mime(data: bytes) -> str | None:
    """Detect image MIME type from magic bytes, or return None if unrecognized."""
    if len(data) < 12:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and data[8:12] in {b"avif", b"avis"}:
        return "image/avif"
    return None


def validate_image_response(resp: HttpResponse, *, max_bytes: int) -> tuple[str, bytes] | None:
    """Validate an HttpResponse as a safe, bounded raster image."""
    if resp.status_code != 200 or not resp.body or len(resp.body) > max_bytes:
        return None
    raw_ct = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    sniffed = sniff_image_mime(resp.body)
    if sniffed is None or sniffed not in ALLOWED_IMAGE_TYPES:
        return None
    if raw_ct and raw_ct not in ALLOWED_IMAGE_TYPES:
        return None
    return sniffed, resp.body


def fetch_article_image(
    url: str,
    http: HttpClient,
    *,
    max_bytes: int,
) -> tuple[str, bytes] | None:
    """Fetch and validate an article lead image via HttpClient."""
    try:
        resp = http.get(url)
    except HttpError as exc:
        logger.warning("stage=image_fetch url=%s error=%s", url, exc)
        return None
    return validate_image_response(resp, max_bytes=max_bytes)


def is_likely_noise_image_url(url: str) -> bool:
    """Return True if URL looks like a tracking pixel, icon, avatar, or SVG/ICO."""
    if not url:
        return True
    if _NOISE_EXT_RE.search(url):
        return True
    return bool(_NOISE_URL_RE.search(url))


def image_url_dedup_key(url: str) -> str:
    """Normalize an image URL by stripping CDN resize/format/tracking query params."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path or "/"
    filtered_qs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _RESIZE_QUERY_PARAMS
    ]
    filtered_qs.sort()
    query = urlencode(filtered_qs)
    return urlunparse((parsed.scheme.lower(), host, path, "", query, ""))


def dedupe_image_candidates(
    candidates: Sequence[ImageCandidate],
    *,
    max_count: int = 5,
) -> list[ImageCandidate]:
    """Filter noise URLs and deduplicate image candidates by normalized URL key."""
    seen: set[str] = set()
    out: list[ImageCandidate] = []
    for cand in candidates:
        if is_likely_noise_image_url(cand.url):
            continue
        key = image_url_dedup_key(cand.url)
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
        if len(out) >= max_count:
            break
    return out


def dhash_hamming_distance(h1: str, h2: str) -> int:
    """Return Hamming distance between two 16-char hex 64-bit dHash strings."""
    if not h1 or not h2 or len(h1) != len(h2):
        return 64
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 64


def is_duplicate_processed_image(
    candidate: ProcessedImage,
    existing: Sequence[ArticleImageMeta],
    *,
    max_hamming: int = 6,
) -> bool:
    """Return True if candidate matches an existing image by SHA-256 or dHash."""
    for item in existing:
        if (
            candidate.content_hash
            and item.content_hash
            and candidate.content_hash == item.content_hash
        ):
            return True
        if (
            candidate.phash
            and item.phash
            and candidate.phash != "0000000000000000"
            and item.phash != "0000000000000000"
            and dhash_hamming_distance(candidate.phash, item.phash) <= max_hamming
        ):
            return True
    return False


_NOISE_CONTAINERS = frozenset({"nav", "header", "footer", "aside", "script", "style"})
_META_PRIORITY = {
    ("property", "og:image"): 0,
    ("property", "og:image:secure_url"): 1,
    ("name", "twitter:image"): 2,
    ("name", "twitter:image:src"): 3,
}


def _normalize_http_image_url(candidate: str | None, base_url: str) -> str | None:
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


def _is_tiny_dim_attr(attrs: dict[str, str | None], *, min_dim: int) -> bool:
    if min_dim <= 0:
        return False
    for key in ("width", "height"):
        raw = attrs.get(key)
        if raw is not None and raw.strip().isdigit() and int(raw.strip()) < min_dim:
            return True
    return False


class _HtmlThumbnailParser(HTMLParser):
    """Lightweight stdlib HTML parser collecting meta preview and content image URLs."""

    def __init__(self, base_url: str, *, min_dim: int = 80) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._min_dim = min_dim
        self._noise_depth = 0
        self.meta_candidates: list[tuple[int, ImageCandidate]] = []
        self.body_candidates: list[ImageCandidate] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in _NOISE_CONTAINERS:
            self._noise_depth += 1
            return
        attr_map = {k.lower(): v for k, v in attrs}
        if tag_lower == "meta":
            self._collect_meta(attr_map)
        elif tag_lower == "link":
            self._collect_link(attr_map)
        elif tag_lower == "img" and self._noise_depth == 0:
            self._collect_img(attr_map)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _NOISE_CONTAINERS and self._noise_depth > 0:
            self._noise_depth -= 1

    def _collect_meta(self, attrs: dict[str, str | None]) -> None:
        content = attrs.get("content")
        for (attr_key, attr_val), rank in _META_PRIORITY.items():
            raw_key = attrs.get(attr_key)
            if raw_key and raw_key.strip().lower() == attr_val:
                if url := _normalize_http_image_url(content, self._base_url):
                    self.meta_candidates.append((rank, ImageCandidate(url=url)))
                return

    def _collect_link(self, attrs: dict[str, str | None]) -> None:
        rel = (attrs.get("rel") or "").lower().split()
        if "image_src" in rel and (
            url := _normalize_http_image_url(attrs.get("href"), self._base_url)
        ):
            self.meta_candidates.append((4, ImageCandidate(url=url)))

    def _collect_img(self, attrs: dict[str, str | None]) -> None:
        if _is_tiny_dim_attr(attrs, min_dim=self._min_dim):
            return
        raw_src = attrs.get("src") or attrs.get("data-src") or attrs.get("data-lazy-src")
        if url := _normalize_http_image_url(raw_src, self._base_url):
            alt = (attrs.get("alt") or "").strip()
            self.body_candidates.append(ImageCandidate(url=url, alt=alt))


def extract_html_image_candidates(
    html: str,
    base_url: str,
    *,
    min_dim: int = 80,
    max_count: int = 10,
) -> list[ImageCandidate]:
    """Extract prioritized lead thumbnail candidates from an HTML document."""
    if not html:
        return []
    parser = _HtmlThumbnailParser(base_url, min_dim=min_dim)
    parser.feed(html)
    parser.close()
    ordered_meta = [cand for _, cand in sorted(parser.meta_candidates, key=lambda item: item[0])]
    return dedupe_image_candidates([*ordered_meta, *parser.body_candidates], max_count=max_count)


def discover_page_image_candidates(
    url: str,
    http: HttpClient,
    *,
    min_dim: int = 80,
    max_count: int = 10,
) -> list[ImageCandidate]:
    """Fetch an article HTML page and extract candidate lead thumbnail URLs."""
    try:
        resp = http.get(url)
    except HttpError as exc:
        logger.debug("stage=page_image_discover url=%s error=%s", url, exc)
        return []
    if resp.status_code >= 400 or not resp.body:
        return []
    raw_ct = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if raw_ct and raw_ct not in {"text/html", "application/xhtml+xml"}:
        return []
    html = resp.body.decode("utf-8", errors="replace")
    return extract_html_image_candidates(
        html,
        resp.final_url or url,
        min_dim=min_dim,
        max_count=max_count,
    )
