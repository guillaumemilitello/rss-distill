"""Pure image validation, filtering, deduplication, and fetching helpers."""

import logging
import re
from collections.abc import Sequence
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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
