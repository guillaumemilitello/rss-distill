"""Integration tests for feed and group icon discovery, overrides, uploads, and UI."""

import io
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from PIL import Image
from tests.fakes import FakeHttpClient, FakePasswordHasher, FixedClock, ManualScheduler

from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher, generate_master_key
from rss_distill.config import AppConfig, FeedConfig, ReaderConfig
from rss_distill.container import build_app
from rss_distill.domain import HttpResponse
from rss_distill.pipeline import run_once
from rss_distill.web import create_app


def _make_png_bytes(color: tuple[int, int, int] = (40, 100, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (128, 128), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_rss_with_icon(
    icon_url: str | None = None,
    *,
    site_url: str = "https://site.example.com",
    post_path: str = "/post-1",
) -> bytes:
    image_tag = (
        f"<image><url>{icon_url}</url><title>Feed</title><link>{site_url}</link></image>"
        if icon_url
        else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <link>{site_url}</link>
    {image_tag}
    <item>
      <title>First Story</title>
      <link>{site_url}{post_path}</link>
      <guid>g1</guid>
      <pubDate>Thu, 01 Jan 2026 11:00:00 GMT</pubDate>
      <description>Summary text</description>
    </item>
  </channel>
</rss>""".encode()


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_feed_icon_auto_discovery_and_favicon_fallback(tmp_path: Path) -> None:
    png_a = _make_png_bytes((200, 40, 40))
    png_b = _make_png_bytes((40, 200, 40))
    http = FakeHttpClient(
        {
            "https://alpha.example.com/rss": HttpResponse(
                status_code=200,
                headers={},
                body=_make_rss_with_icon(
                    "https://cdn.alpha.example.com/logo.png",
                    site_url="https://alpha.example.com",
                ),
                final_url="https://alpha.example.com/rss",
            ),
            "https://cdn.alpha.example.com/logo.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=png_a,
                final_url="https://cdn.alpha.example.com/logo.png",
            ),
            "https://beta.example.com/rss": HttpResponse(
                status_code=200,
                headers={},
                body=_make_rss_with_icon(None, site_url="https://beta.example.com"),
                final_url="https://beta.example.com/rss",
            ),
            "https://beta.example.com/favicon.ico": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=png_b,
                final_url="https://beta.example.com/favicon.ico",
            ),
        }
    )
    cfg = AppConfig(
        server={"db_path": str(tmp_path / "app.db")},
        reader=ReaderConfig(refresh_interval_minutes=0, on_demand_processing=True),
        feeds=[
            FeedConfig(name="Alpha", url="https://alpha.example.com/rss", category="Tech"),
            FeedConfig(name="Beta", url="https://beta.example.com/rss", category="Science"),
        ],
    )
    container = build_app(
        cfg,
        overrides={
            "http": http,
            "clock": FixedClock(),
            "scheduler": ManualScheduler(),
        },
    )
    run_once(
        config=container.config,
        clock=container.clock,
        http=container.http,
        feed_parser=container.feed_parser,
        extractor=container.extractor,
        deduplicator=container.deduplicator,
        compressor=container.compressor,
        repo=container.repository,
        image_processor=container.image_processor,
        trigger="cli",
    )

    cfg_path = tmp_path / "config.yaml"
    app = create_app(container, config_path=cfg_path, enable_scheduler=False, require_auth=False)
    with TestClient(app) as client:
        status_resp = client.get("/api/feeds/status")
        assert status_resp.status_code == 200
        feeds_data = {f["name"]: f for f in status_resp.json()["feeds"]}
        assert feeds_data["Alpha"]["icon"]["kind"] == "image"
        assert feeds_data["Alpha"]["icon"]["source"] == "feed"
        assert feeds_data["Beta"]["icon"]["kind"] == "image"
        assert feeds_data["Beta"]["icon"]["source"] == "feed"

        icon_resp = client.get(feeds_data["Alpha"]["icon"]["value"])
        assert icon_resp.status_code == 200
        assert icon_resp.headers["content-type"] == "image/webp"

        articles_resp = client.get("/api/articles")
        assert articles_resp.status_code == 200
        items = articles_resp.json()["articles"]
        assert len(items) == 2
        assert all(item["feed_icon"]["kind"] == "image" for item in items)


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_feed_and_group_icon_overrides_and_upload_in_settings(tmp_path: Path) -> None:
    png_upload = _make_png_bytes((10, 20, 30))
    png_url = _make_png_bytes((90, 90, 240))
    http = FakeHttpClient(
        {
            "https://alpha.example.com/rss": HttpResponse(
                status_code=200,
                headers={},
                body=_make_rss_with_icon(None),
                final_url="https://alpha.example.com/rss",
            ),
            "https://custom.example.com/badge.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=png_url,
                final_url="https://custom.example.com/badge.png",
            ),
        }
    )
    cfg = AppConfig(
        server={"db_path": str(tmp_path / "app.db")},
        reader=ReaderConfig(refresh_interval_minutes=0, on_demand_processing=True),
        feeds=[FeedConfig(name="Alpha", url="https://alpha.example.com/rss", category="Tech")],
    )
    cfg_path = tmp_path / "config.yaml"
    container = build_app(
        cfg,
        overrides={"http": http, "clock": FixedClock(), "scheduler": ManualScheduler()},
    )
    container.repository.upsert_feed("https://alpha.example.com/rss", "Alpha", "Tech")
    app = create_app(container, config_path=cfg_path, enable_scheduler=False, require_auth=False)

    with TestClient(app) as client:
        # 1. Override feed icon with Emoji
        resp = client.post(
            "/settings/feeds/update",
            data={
                "original_url": "https://alpha.example.com/rss",
                "name": "Alpha",
                "category": "Tech",
                "icon": "🚀",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        # 2. Override group icon with Emoji
        resp_grp = client.post(
            "/settings/groups/icon",
            data={"category": "Tech", "icon": "💻"},
            follow_redirects=False,
        )
        assert resp_grp.status_code == 303

        # Verify both render on /articles
        art_page = client.get("/articles")
        assert art_page.status_code == 200
        soup = BeautifulSoup(art_page.text, "html.parser")
        emojis = [el.get_text(strip=True) for el in soup.select(".entity-icon-emoji")]
        assert "💻" in emojis
        assert "🚀" in emojis

        # 3. Override feed icon via HTTP(S) URL
        resp_url = client.post(
            "/settings/feeds/update",
            data={
                "original_url": "https://alpha.example.com/rss",
                "name": "Alpha",
                "category": "Tech",
                "icon": "https://custom.example.com/badge.png",
            },
            follow_redirects=False,
        )
        assert resp_url.status_code == 303
        status_url = client.get("/api/feeds/status").json()["feeds"][0]
        assert status_url["icon"]["kind"] == "image"
        assert status_url["icon"]["source"] == "override"
        assert status_url["icon"]["value"].startswith("/api/icons/url:")

        # 4. Upload local PNG file for feed icon
        resp_upload = client.post(
            "/settings/feeds/update",
            data={
                "original_url": "https://alpha.example.com/rss",
                "name": "Alpha",
                "category": "Tech",
            },
            files={"icon_file": ("custom.png", png_upload, "image/png")},
            follow_redirects=False,
        )
        assert resp_upload.status_code == 303
        status_up = client.get("/api/feeds/status").json()["feeds"][0]
        assert status_up["icon"]["kind"] == "image"
        assert status_up["icon"]["source"] == "override"
        assert status_up["icon"]["value"].startswith("/api/icons/upload:")
        assert client.get(status_up["icon"]["value"]).status_code == 200

        # 5. Reset feed icon back to default/auto
        resp_reset = client.post(
            "/settings/feeds/update",
            data={
                "original_url": "https://alpha.example.com/rss",
                "name": "Alpha",
                "category": "Tech",
                "clear_icon": "1",
            },
            follow_redirects=False,
        )
        assert resp_reset.status_code == 303
        status_reset = client.get("/api/feeds/status").json()["feeds"][0]
        assert status_reset["icon"]["kind"] == "default"

        # 6. Settings page shows Group Icons section
        settings_page = client.get("/settings?section=feeds")
        assert settings_page.status_code == 200
        assert "Group Icons (1)" in settings_page.text
        assert "💻" in settings_page.text


@pytest.mark.enable_socket  # FastAPI TestClient uses asyncio socketpair on Windows
def test_site_favicon_and_brand_mark_assets_served_publicly(tmp_path: Path) -> None:
    cfg = AppConfig(
        server={"db_path": str(tmp_path / "app.db")},
        reader=ReaderConfig(refresh_interval_minutes=0, on_demand_processing=True),
        feeds=[],
    )
    container = build_app(
        cfg,
        overrides={
            "http": FakeHttpClient({}),
            "clock": FixedClock(),
            "scheduler": ManualScheduler(),
            "password_hasher": FakePasswordHasher(),
            "secret_cipher": AesGcmSecretCipher(master_key=generate_master_key()),
        },
    )
    app = create_app(
        container,
        config_path=tmp_path / "config.yaml",
        enable_scheduler=False,
        require_auth=True,
    )
    expected_assets = {
        "/favicon.svg": "image/svg+xml",
        "/favicon.ico": "image/x-icon",
        "/favicon-32x32.png": "image/png",
        "/apple-touch-icon.png": "image/png",
        "/icon-192.png": "image/png",
        "/icon-512.png": "image/png",
        "/icon-maskable-192.png": "image/png",
        "/icon-maskable-512.png": "image/png",
        "/site.webmanifest": "application/manifest+json",
        "/sw.js": "application/javascript",
    }
    with TestClient(app) as client:
        for path, expected_ct in expected_assets.items():
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == 200, path
            assert resp.headers["content-type"].startswith(expected_ct)
            assert len(resp.content) > 0
            assert "set-cookie" not in resp.headers, f"{path} should not set cookies"

        # Public health probe should also not mint CSRF cookies
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert "set-cookie" not in hz.headers

        # Service worker headers allow root scope and bypass stale caching
        sw_resp = client.get("/sw.js")
        assert sw_resp.headers["cache-control"] == "no-cache"
        assert sw_resp.headers["service-worker-allowed"] == "/"

        # Manifest has required Android standalone WebAPK fields and maskable icons
        manifest_resp = client.get("/site.webmanifest")
        assert manifest_resp.headers["cache-control"] == "no-cache"
        manifest = manifest_resp.json()
        assert manifest["id"] == "/"
        assert manifest["scope"] == "/"
        assert manifest["start_url"] == "/articles"
        assert manifest["display"] == "standalone"
        icon_keys = {(ic["src"], ic["sizes"], ic.get("purpose")) for ic in manifest["icons"]}
        assert ("/icon-192.png", "192x192", "any") in icon_keys
        assert ("/icon-512.png", "512x512", "any") in icon_keys
        assert ("/icon-maskable-192.png", "192x192", "maskable") in icon_keys
        assert ("/icon-maskable-512.png", "512x512", "maskable") in icon_keys

        login_resp = client.get("/login")
        assert login_resp.status_code == 200
        csp = login_resp.headers["content-security-policy"]
        assert "worker-src 'self'" in csp
        assert "manifest-src 'self'" in csp
        soup = BeautifulSoup(login_resp.text, "html.parser")
        hrefs = {link.get("href") for link in soup.select("head link")}
        assert "/favicon.svg" in hrefs
        assert "/favicon-32x32.png" in hrefs
        assert "/favicon.ico" in hrefs
        assert "/apple-touch-icon.png" in hrefs
        assert "/site.webmanifest" in hrefs
        meta_names = {m.get("name"): m.get("content") for m in soup.select("head meta[name]")}
        assert meta_names.get("mobile-web-app-capable") == "yes"
        assert meta_names.get("apple-mobile-web-app-capable") == "yes"
        assert meta_names.get("apple-mobile-web-app-title")
        assert meta_names.get("apple-mobile-web-app-status-bar-style")
        scripts = [s.get_text() for s in soup.select("script[nonce]")]
        assert any('serviceWorker.register("/sw.js"' in txt for txt in scripts)
        assert soup.select_one(".brand-mark svg rect[fill='#172554']") is not None
