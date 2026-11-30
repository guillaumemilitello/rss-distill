"""Pure image validation and fetching helpers."""

import logging

from rss_distill.domain import HttpResponse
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
