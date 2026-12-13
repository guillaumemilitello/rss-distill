"""Unit tests for core/icons.py and config icon validation."""

import pytest

from rss_distill.adapters.images_pillow import PillowImageProcessor
from rss_distill.config import AppConfig, FeedConfig, validate_icon_spec
from rss_distill.core.icons import (
    candidate_feed_icon_urls,
    classify_icon_spec,
    fetch_icon_bytes,
    icon_upload_key,
    icon_url_key,
    prepare_icon_bytes,
    resolve_feed_icon,
    resolve_group_icon,
    sniff_icon_mime,
    validate_icon_response,
)
from rss_distill.domain import Feed, HttpResponse
from rss_distill.ports import HttpError
from tests.fakes import FakeHttpClient

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
ICO_BYTES = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x00\x00"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("🚀", "🚀"),
        ("AI", "AI"),
        ("https://example.com/icon.png", "https://example.com/icon.png"),
        ("http://example.com/favicon.ico", "http://example.com/favicon.ico"),
        ("upload:0123456789abcdef", "upload:0123456789abcdef"),
    ],
)
def test_validate_icon_spec_accepts_valid(raw: str | None, expected: str | None) -> None:
    assert validate_icon_spec(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "ftp://example.com/icon.png",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "https:///missing-host.png",
        "a" * 17,
    ],
)
def test_validate_icon_spec_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError, match="Icon"):
        validate_icon_spec(bad)


def test_config_validates_group_icons_and_drops_blanks() -> None:
    cfg = AppConfig(
        feeds=[FeedConfig(name="Test", url="https://example.com/rss", icon=" 🚀 ")],
        group_icons={" Tech ": "💻", "Empty": "   "},
    )
    assert cfg.feeds[0].icon == "🚀"
    assert cfg.group_icons == {"Tech": "💻"}


def test_classify_icon_spec_and_sniff_mime() -> None:
    assert classify_icon_spec(None) is None
    assert classify_icon_spec("📰") == ("emoji", "📰")
    assert classify_icon_spec("https://example.com/a.png") == ("url", "https://example.com/a.png")
    assert classify_icon_spec("upload:0123456789abcdef") == ("upload", "upload:0123456789abcdef")

    assert sniff_icon_mime(PNG_BYTES) == "image/png"
    assert sniff_icon_mime(ICO_BYTES) == "image/x-icon"
    assert sniff_icon_mime(b"<svg></svg>") is None


def test_validate_and_fetch_icon_bytes() -> None:
    ico_resp = HttpResponse(
        status_code=200,
        headers={"content-type": "image/x-icon"},
        body=ICO_BYTES,
        final_url="https://example.com/favicon.ico",
    )
    assert validate_icon_response(ico_resp, max_bytes=1024) == ("image/x-icon", ICO_BYTES)

    svg_resp = HttpResponse(
        status_code=200,
        headers={"content-type": "image/svg+xml"},
        body=b"<svg></svg>",
        final_url="https://example.com/bad.svg",
    )
    assert validate_icon_response(svg_resp, max_bytes=1024) is None

    http = FakeHttpClient(
        {
            "https://example.com/ok.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=PNG_BYTES,
                final_url="https://example.com/ok.png",
            ),
            "https://example.com/err.png": HttpError("timeout"),
        }
    )
    assert fetch_icon_bytes("https://example.com/ok.png", http, max_bytes=1024) == (
        "image/png",
        PNG_BYTES,
    )
    assert fetch_icon_bytes("https://example.com/err.png", http, max_bytes=1024) is None


def test_prepare_icon_bytes_with_processor() -> None:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(10, 20, 30)).save(buf, format="PNG")
    real_png = buf.getvalue()

    assert prepare_icon_bytes(b"<svg/>", max_bytes=1024) is None
    assert prepare_icon_bytes(PNG_BYTES, max_bytes=4) is None
    assert (
        prepare_icon_bytes(PNG_BYTES, max_bytes=1024, image_processor=PillowImageProcessor())
        is None
    )
    res = prepare_icon_bytes(real_png, max_bytes=4096, image_processor=PillowImageProcessor())
    assert res is not None
    assert res[0] == "image/webp"


def test_candidate_feed_icon_urls_priority_and_dedupe() -> None:
    assert candidate_feed_icon_urls(
        "https://cdn.example.com/logo.png",
        "https://example.com/blog",
        "https://feeds.example.com/rss.xml",
    ) == [
        "https://cdn.example.com/logo.png",
        "https://example.com/favicon.ico",
        "https://feeds.example.com/favicon.ico",
    ]
    assert candidate_feed_icon_urls(
        "https://example.com/favicon.ico",
        "https://example.com/news",
        "https://example.com/rss",
    ) == ["https://example.com/favicon.ico"]


def test_resolve_feed_and_group_icon_precedence() -> None:
    feed = Feed(
        id=1,
        url="https://example.com/rss",
        name="Example",
        category="Tech",
        icon_key="feed:1:0123456789ab",
    )
    url = "https://example.com/override.png"
    u_key = icon_url_key(url)
    up_key = icon_upload_key(PNG_BYTES)
    cached = {"feed:1:0123456789ab", u_key, up_key}

    # Emoji override wins over discovered feed icon
    res_emoji = resolve_feed_icon(feed, "🚀", cached)
    assert res_emoji.kind == "emoji"
    assert res_emoji.value == "🚀"
    assert res_emoji.source == "override"

    # URL override wins when cached
    res_url = resolve_feed_icon(feed, url, cached)
    assert res_url.kind == "image"
    assert res_url.value == f"/api/icons/{u_key}"
    assert res_url.source == "override"

    # Upload override wins when cached
    res_up = resolve_feed_icon(feed, up_key, cached)
    assert res_up.kind == "image"
    assert res_up.value == f"/api/icons/{up_key}"
    assert res_up.source == "override"

    # Falls back to discovered feed icon when no override
    res_feed = resolve_feed_icon(feed, None, cached)
    assert res_feed.kind == "image"
    assert res_feed.value == "/api/icons/feed:1:0123456789ab"
    assert res_feed.source == "feed"

    # Falls back to default when nothing cached
    res_default = resolve_feed_icon(feed, None, set())
    assert res_default.kind == "default"
    assert res_default.source == "default"

    # Group icon resolution
    assert resolve_group_icon("💻", cached).value == "💻"
    assert resolve_group_icon(up_key, cached).value == f"/api/icons/{up_key}"
    assert resolve_group_icon(None, cached).kind == "default"
