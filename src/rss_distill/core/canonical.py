"""Pure URL canonicalization, hashing, and deterministic UUID generation."""

import hashlib
import uuid
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_TRACKING_EXACT = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref"})
RSS_DISTILL_UUID_NAMESPACE = uuid.UUID("7f3b5c1a-4e2d-4c8a-9b1f-2a6e8d0c3f51")


def _is_tracking_param(key: str) -> bool:
    lower = key.lower()
    return lower.startswith("utm_") or lower in _TRACKING_EXACT


def is_safe_http_url(url: str) -> bool:
    """Return True iff url is an http/https URL with a netloc and no control chars."""
    if not url or any(ch in url for ch in ("\r", "\n", "\x00")):
        return False
    parsed = urlparse(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def canonicalize_url(url: str) -> str:
    """Normalize a URL by stripping tracking params, www., fragment, and trailing slash."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]

    path = parsed.path
    if path.endswith("/") and len(path) > 1:
        path = path.rstrip("/")
    elif path == "/":
        path = ""

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    filtered_params.sort(key=lambda item: (item[0], item[1]))
    query = urlencode(filtered_params)

    return urlunparse((scheme, netloc, path, "", query, ""))


def hash_url(canonical_url: str) -> str:
    """Return the SHA-256 hex digest of a canonical URL."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def article_uuid(canonical_url: str) -> str:
    """Return a deterministic UUIDv5 derived from the canonical article URL."""
    return str(uuid.uuid5(RSS_DISTILL_UUID_NAMESPACE, canonical_url))
