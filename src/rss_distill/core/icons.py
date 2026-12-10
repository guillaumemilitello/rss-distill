"""Pure icon classification, validation, discovery, and resolution helpers."""

import hashlib
import logging
import re
from typing import Literal
from urllib.parse import urljoin, urlparse

from rss_distill.core.images import ALLOWED_IMAGE_TYPES, sniff_image_mime
from rss_distill.domain import Feed, HttpResponse, ResolvedIcon
from rss_distill.ports import HttpClient, HttpError, ImageProcessor

logger = logging.getLogger(__name__)

ICON_MAX_DIMENSION = 64
ICON_RETRY_HOURS = 24
ICON_KEY_RE = re.compile(r"^(?:feed:\d+:[0-9a-f]{12}|url:[0-9a-f]{16}|upload:[0-9a-f]{16,64})$")
_ALLOWED_ICON_CONTENT_TYPES = ALLOWED_IMAGE_TYPES | frozenset(
    {
        "image/x-icon",
        "image/vnd.microsoft.icon",
        "application/octet-stream",
    }
)


def icon_url_key(url: str) -> str:
    """Return a deterministic content-addressed icon key for an override URL."""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return f"url:{digest}"


def icon_upload_key(data: bytes) -> str:
    """Return a deterministic content-addressed icon key for uploaded image bytes."""
    digest = hashlib.sha256(data).hexdigest()[:16]
    return f"upload:{digest}"


def feed_icon_key(feed_id: int, source_url: str) -> str:
    """Return a deterministic icon key for an auto-discovered feed icon."""
    digest = hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:12]
    return f"feed:{feed_id}:{digest}"


def classify_icon_spec(spec: str | None) -> tuple[Literal["emoji", "url", "upload"], str] | None:
    """Classify a configured icon override into ('emoji'|'url'|'upload', normalized_value)."""
    if spec is None:
        return None
    cleaned = spec.strip()
    if not cleaned:
        return None
    if cleaned.startswith("upload:") and ICON_KEY_RE.fullmatch(cleaned):
        return "upload", cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return "url", cleaned
    return "emoji", cleaned


def sniff_icon_mime(data: bytes) -> str | None:
    """Detect raster or ICO image MIME type from magic bytes."""
    raster = sniff_image_mime(data)
    if raster is not None:
        return raster
    if len(data) >= 6 and data[:4] == b"\x00\x00\x01\x00":
        count = int.from_bytes(data[4:6], "little")
        if count >= 1:
            return "image/x-icon"
    return None


def validate_icon_response(resp: HttpResponse, *, max_bytes: int) -> tuple[str, bytes] | None:
    """Validate an HttpResponse as a safe, bounded raster or ICO icon."""
    if resp.status_code != 200 or not resp.body or len(resp.body) > max_bytes:
        return None
    raw_ct = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    sniffed = sniff_icon_mime(resp.body)
    if sniffed is None:
        return None
    if raw_ct and raw_ct not in _ALLOWED_ICON_CONTENT_TYPES:
        return None
    return sniffed, resp.body


def prepare_icon_bytes(
    data: bytes,
    *,
    max_bytes: int,
    image_processor: ImageProcessor | None = None,
) -> tuple[str, bytes] | None:
    """Validate raw icon bytes and optionally downscale/convert to compact WebP."""
    if not data or len(data) > max_bytes:
        return None
    sniffed = sniff_icon_mime(data)
    if sniffed is None:
        return None
    if image_processor is not None:
        return image_processor.process(data, sniffed, max_dimension=ICON_MAX_DIMENSION)
    return sniffed, data


def fetch_icon_bytes(
    url: str,
    http: HttpClient,
    *,
    max_bytes: int,
    image_processor: ImageProcessor | None = None,
) -> tuple[str, bytes] | None:
    """Fetch, validate, and optionally resize an icon URL via HttpClient."""
    try:
        resp = http.get(url)
    except HttpError as exc:
        logger.debug("stage=icon_fetch url=%s error=%s", url, exc)
        return None
    validated = validate_icon_response(resp, max_bytes=max_bytes)
    if validated is None:
        return None
    mime, body = validated
    if image_processor is not None:
        return image_processor.process(body, mime, max_dimension=ICON_MAX_DIMENSION)
    return mime, body


def _origin_favicon_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return urljoin(f"{parsed.scheme}://{parsed.netloc}", "/favicon.ico")


def candidate_feed_icon_urls(
    parsed_icon_url: str | None,
    site_url: str | None,
    feed_url: str,
) -> list[str]:
    """Return deduplicated candidate icon URLs in priority order."""
    candidates: list[str] = []
    for candidate in (
        parsed_icon_url,
        _origin_favicon_url(site_url),
        _origin_favicon_url(feed_url),
    ):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def resolve_icon_spec(
    spec: str | None,
    cached_keys: set[str],
    *,
    source: Literal["override", "feed"] = "override",
) -> ResolvedIcon | None:
    """Resolve an explicit emoji, URL, or upload spec into a UI-ready ResolvedIcon."""
    classified = classify_icon_spec(spec)
    if classified is None:
        return None
    kind, val = classified
    if kind == "emoji":
        return ResolvedIcon(kind="emoji", value=val, source=source)
    key = val if kind == "upload" else icon_url_key(val)
    if key in cached_keys:
        return ResolvedIcon(kind="image", value=f"/api/icons/{key}", source=source)
    return None


def resolve_feed_icon(
    feed: Feed | None,
    icon_spec: str | None,
    cached_keys: set[str],
) -> ResolvedIcon:
    """Resolve the active UI icon for a feed (override > discovered feed icon > default)."""
    if icon_spec:
        resolved = resolve_icon_spec(icon_spec, cached_keys, source="override")
        if resolved is not None:
            return resolved
    if feed is not None and feed.icon_key and feed.icon_key in cached_keys:
        return ResolvedIcon(kind="image", value=f"/api/icons/{feed.icon_key}", source="feed")
    return ResolvedIcon(kind="default", value=None, source="default")


def resolve_group_icon(icon_spec: str | None, cached_keys: set[str]) -> ResolvedIcon:
    """Resolve the active UI icon for a category group (override > default folder)."""
    if icon_spec:
        resolved = resolve_icon_spec(icon_spec, cached_keys, source="override")
        if resolved is not None:
            return resolved
    return ResolvedIcon(kind="default", value=None, source="default")
