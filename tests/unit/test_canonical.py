"""Unit tests for URL canonicalization and hashing."""

import pytest

from rss_distill.core.canonical import canonicalize_url, hash_url, is_safe_http_url


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://example.com/article", "https://example.com/article"),
        ("HTTPS://EXAMPLE.COM/article", "https://example.com/article"),
        ("https://www.example.com/article", "https://example.com/article"),
        ("https://WWW.Example.COM/article/", "https://example.com/article"),
        ("https://example.com/", "https://example.com"),
        ("https://example.com", "https://example.com"),
        ("https://example.com/a/b/#section", "https://example.com/a/b"),
        ("https://example.com/a?utm_source=rss&id=1", "https://example.com/a?id=1"),
        ("https://example.com/a?utm_medium=email&utm_campaign=x", "https://example.com/a"),
        ("https://example.com/a?fbclid=123&gclid=456", "https://example.com/a"),
        ("https://example.com/a?mc_cid=abc&mc_eid=def&ref=hn", "https://example.com/a"),
        ("https://example.com/a?b=2&a=1", "https://example.com/a?a=1&b=2"),
        ("https://example.com/a?b=2&b=1", "https://example.com/a?b=1&b=2"),
        ("https://example.com/a?UTM_SOURCE=x&q=hello", "https://example.com/a?q=hello"),
        ("  https://www.example.com/post/?ref=twitter#top  ", "https://example.com/post"),
        ("http://sub.example.com/path/to/page/", "http://sub.example.com/path/to/page"),
    ],
)
def test_canonicalize_url(raw_url: str, expected: str) -> None:
    assert canonicalize_url(raw_url) == expected


def test_hash_url_is_deterministic_sha256() -> None:
    h1 = hash_url("https://example.com/article")
    h2 = hash_url("https://example.com/article")
    assert h1 == h2
    assert len(h1) == 64
    assert h1 != hash_url("https://example.com/other")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.com/post", True),
        ("http://example.com/post", True),
        ("javascript:alert(1)", False),
        ("data:text/html,<script>alert(1)</script>", False),
        ("vbscript:msgbox(1)", False),
        ("file:///etc/passwd", False),
        ("https://example.com/a\nb", False),
        ("https://example.com/a\rb", False),
        ("https://example.com/a\x00b", False),
        ("", False),
        ("https:///no-host", False),
    ],
)
def test_is_safe_http_url(url: str, expected: bool) -> None:
    assert is_safe_http_url(url) is expected
