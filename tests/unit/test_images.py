"""Unit tests for core/images.py."""

import pytest

from rss_distill.core.images import (
    fetch_article_image,
    sniff_image_mime,
    validate_image_response,
)
from rss_distill.domain import HttpResponse
from rss_distill.ports import HttpError
from tests.fakes import FakeHttpClient

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
GIF_BYTES = b"GIF89a" + b"\x00" * 16
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 8
AVIF_BYTES = b"\x00\x00\x00\x1cftypavif" + b"\x00" * 8


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (PNG_BYTES, "image/png"),
        (JPEG_BYTES, "image/jpeg"),
        (GIF_BYTES, "image/gif"),
        (WEBP_BYTES, "image/webp"),
        (AVIF_BYTES, "image/avif"),
        (b"<svg></svg>", None),
        (b"short", None),
    ],
)
def test_sniff_image_mime(data: bytes, expected: str | None) -> None:
    assert sniff_image_mime(data) == expected


def test_validate_image_response_rejects_svg_and_oversized() -> None:
    svg_resp = HttpResponse(
        status_code=200,
        headers={"content-type": "image/svg+xml"},
        body=b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
        final_url="https://example.com/a.svg",
    )
    assert validate_image_response(svg_resp, max_bytes=1024) is None

    big_resp = HttpResponse(
        status_code=200,
        headers={"content-type": "image/png"},
        body=PNG_BYTES + b"\x00" * 100,
        final_url="https://example.com/big.png",
    )
    assert validate_image_response(big_resp, max_bytes=32) is None


def test_fetch_article_image_success_and_http_error() -> None:
    http = FakeHttpClient(
        {
            "https://example.com/ok.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png; charset=binary"},
                body=PNG_BYTES,
                final_url="https://example.com/ok.png",
            ),
            "https://example.com/fail.png": HttpError("timeout"),
        }
    )
    res = fetch_article_image("https://example.com/ok.png", http, max_bytes=1024)
    assert res == ("image/png", PNG_BYTES)
    assert fetch_article_image("https://example.com/fail.png", http, max_bytes=1024) is None
