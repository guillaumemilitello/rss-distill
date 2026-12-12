"""Unit tests for core/images.py."""

import pytest

from rss_distill.core.images import (
    dedupe_image_candidates,
    dhash_hamming_distance,
    discover_page_image_candidates,
    extract_html_image_candidates,
    fetch_article_image,
    image_url_dedup_key,
    is_duplicate_processed_image,
    is_likely_noise_image_url,
    sniff_image_mime,
    validate_image_response,
)
from rss_distill.domain import (
    ArticleImageMeta,
    HttpResponse,
    ImageCandidate,
    ProcessedImage,
)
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


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.example.com/photo.jpg", False),
        ("https://example.com/1x1.gif", True),
        ("https://example.com/pixel.png?id=123", True),
        ("https://example.com/logo.svg", True),
        ("https://example.com/favicon.ico", True),
        ("https://www.gravatar.com/avatar/abc", True),
    ],
)
def test_is_likely_noise_image_url(url: str, expected: bool) -> None:
    assert is_likely_noise_image_url(url) is expected


def test_dedupe_image_candidates_normalizes_cdn_resize_params_and_caps() -> None:
    candidates = [
        ImageCandidate(url="https://www.example.com/img/hero.jpg?w=1200&q=80", alt="Hero"),
        ImageCandidate(url="https://example.com/img/hero.jpg?w=400&fm=webp", alt="Hero small"),
        ImageCandidate(url="https://example.com/pixel.gif"),
        ImageCandidate(url="https://example.com/img/chart.png", alt="Chart"),
        ImageCandidate(url="https://example.com/img/photo3.jpg"),
    ]
    deduped = dedupe_image_candidates(candidates, max_count=2)
    assert [c.url for c in deduped] == [
        "https://www.example.com/img/hero.jpg?w=1200&q=80",
        "https://example.com/img/chart.png",
    ]
    assert image_url_dedup_key(candidates[0].url) == image_url_dedup_key(candidates[1].url)


def test_is_duplicate_processed_image_by_hash_and_dhash() -> None:
    existing = [
        ArticleImageMeta(
            id=1,
            article_id=10,
            position=0,
            source_url="https://example.com/a.jpg",
            content_type="image/webp",
            size_bytes=100,
            content_hash="abc123",
            phash="0f0f0f0f0f0f0f0f",
        )
    ]
    exact_dup = ProcessedImage(
        content_type="image/webp",
        data=b"x",
        width=200,
        height=200,
        content_hash="abc123",
        phash="ffffffffffffffff",
    )
    near_dup = ProcessedImage(
        content_type="image/webp",
        data=b"y",
        width=200,
        height=200,
        content_hash="def456",
        phash="0f0f0f0f0f0f0f0e",  # 1 bit difference
    )
    distinct = ProcessedImage(
        content_type="image/webp",
        data=b"z",
        width=200,
        height=200,
        content_hash="ghi789",
        phash="f0f0f0f0f0f0f0f0",
    )
    assert dhash_hamming_distance("0f0f0f0f0f0f0f0f", "0f0f0f0f0f0f0f0e") == 1
    assert is_duplicate_processed_image(exact_dup, existing) is True
    assert is_duplicate_processed_image(near_dup, existing) is True
    assert is_duplicate_processed_image(distinct, existing) is False


def test_extract_html_image_candidates_prioritizes_meta_and_skips_noise() -> None:
    html = """
    <html>
      <head>
        <meta name="twitter:image" content="/images/twitter.jpg">
        <meta property="og:image" content="/images/og.jpg">
        <link rel="image_src" href="/images/link.jpg">
      </head>
      <body>
        <header><img src="/images/logo.png" alt="Logo"></header>
        <nav><img src="/images/nav.png"></nav>
        <article>
          <img src="data:image/png;base64,AAAA">
          <img src="/images/tiny.png" width="24" height="24">
          <img src="/images/pixel.gif">
          <img data-src="/images/hero.webp" alt="Article hero">
        </article>
        <footer><img src="/images/footer.png"></footer>
      </body>
    </html>
    """
    candidates = extract_html_image_candidates(html, "https://example.com/posts/1")
    assert [(c.url, c.alt) for c in candidates] == [
        ("https://example.com/images/og.jpg", ""),
        ("https://example.com/images/twitter.jpg", ""),
        ("https://example.com/images/link.jpg", ""),
        ("https://example.com/images/hero.webp", "Article hero"),
    ]


def test_discover_page_image_candidates_handles_redirects_errors_and_non_html() -> None:
    html = b'<html><head><meta property="og:image" content="thumb.png"></head></html>'
    http = FakeHttpClient(
        {
            "https://example.com/article": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=html,
                final_url="https://cdn.example.com/posts/1/",
            ),
            "https://example.com/doc.pdf": HttpResponse(
                status_code=200,
                headers={"content-type": "application/pdf"},
                body=b"%PDF-1.4",
                final_url="https://example.com/doc.pdf",
            ),
            "https://example.com/error": HttpError("timeout"),
        }
    )
    assert [c.url for c in discover_page_image_candidates("https://example.com/article", http)] == [
        "https://cdn.example.com/posts/1/thumb.png"
    ]
    assert discover_page_image_candidates("https://example.com/doc.pdf", http) == []
    assert discover_page_image_candidates("https://example.com/error", http) == []
