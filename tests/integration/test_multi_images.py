"""Integration tests for feed lead-image prefetch and multi-image caching."""

import io
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image
from tests.fakes import FakeHttpClient, FixedClock

from rss_distill.adapters.extract import Bs4Strategy, TieredExtractor
from rss_distill.adapters.feed_feedparser import FeedparserParser
from rss_distill.adapters.images_pillow import PillowImageProcessor
from rss_distill.adapters.repo_sqlite import SqliteRepository
from rss_distill.config import AppConfig, ExtractionConfig, FeedConfig, ReaderConfig
from rss_distill.domain import HttpResponse
from rss_distill.pipeline import extract_single_article, fetch_stage


def _make_png(width: int, height: int, *, pattern: str = "solid") -> bytes:
    img = Image.new("RGB", (width, height), color=(30, 90, 180))
    if pattern == "gradient":
        for x in range(width):
            for y in range(height):
                val = ((width - x) * 255) // width
                img.putpixel((x, y), (val, (y * 255) // height, 100))
    elif pattern == "stripes":
        for x in range(width):
            for y in range(height):
                c = 240 if ((x // 20) + (y // 20)) % 2 == 0 else 20
                img.putpixel((x, y), (c, 40, 255 - c))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_feed_fetch_prefetch_lead_image_and_on_demand_multi_image_dedup(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel>
    <title>Img Feed</title>
    <link>https://example.com</link>
    <item>
      <guid>g-1</guid>
      <title>Multi Image Story</title>
      <link>https://example.com/story-1</link>
      <media:content url="https://example.com/lead.png?w=800" medium="image" />
    </item>
  </channel>
</rss>"""
    article_html = (
        "<html><head>"
        '<meta property="og:image" content="https://example.com/lead.png?w=400">'
        "</head><body><article>"
        "<p>Long enough article body " + ("word " * 140) + "</p>"
        '<img src="https://example.com/lead-dup-resolution.png" alt="Lead dup">'
        '<img src="https://example.com/tiny-pixel.png" width="16" height="16" alt="Pixel">'
        '<img src="https://example.com/chart.png" alt="Sales chart">'
        "</article></body></html>"
    ).encode()

    lead_bytes = _make_png(240, 180, pattern="gradient")
    # Different URL & size, visually identical gradient -> caught by dHash!
    dup_img = Image.open(io.BytesIO(lead_bytes)).resize((160, 120), Image.Resampling.LANCZOS)
    dup_buf = io.BytesIO()
    dup_img.save(dup_buf, format="PNG")
    dup_bytes = dup_buf.getvalue()

    tiny_bytes = _make_png(16, 16)
    chart_bytes = _make_png(220, 140, pattern="stripes")

    http = FakeHttpClient(
        {
            "https://example.com/rss.xml": HttpResponse(
                status_code=200,
                headers={"content-type": "application/rss+xml"},
                body=rss_xml,
                final_url="https://example.com/rss.xml",
            ),
            "https://example.com/lead.png?w=800": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=lead_bytes,
                final_url="https://example.com/lead.png?w=800",
            ),
            "https://example.com/story-1": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=article_html,
                final_url="https://example.com/story-1",
            ),
            "https://example.com/lead-dup-resolution.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=dup_bytes,
                final_url="https://example.com/lead-dup-resolution.png",
            ),
            "https://example.com/tiny-pixel.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=tiny_bytes,
                final_url="https://example.com/tiny-pixel.png",
            ),
            "https://example.com/chart.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=chart_bytes,
                final_url="https://example.com/chart.png",
            ),
        }
    )

    cfg = AppConfig(
        reader=ReaderConfig(on_demand_processing=True, min_words=20),
        extraction=ExtractionConfig(
            strategies=["bs4"],
            fetch_images=True,
            fetch_images_on_feed_fetch=True,
            max_images_per_article=5,
            min_image_dimension=80,
        ),
        feeds=[FeedConfig(name="Img Feed", url="https://example.com/rss.xml", category="Tech")],
    )
    repo = SqliteRepository(str(tmp_path / "test.db"))
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    img_proc = PillowImageProcessor()

    ok, failed, new_count = fetch_stage(
        config=cfg,
        clock=clock,
        http=http,
        feed_parser=FeedparserParser(),
        repo=repo,
        force=True,
        image_processor=img_proc,
    )
    assert (ok, failed, new_count) == (1, 0, 1)

    articles = repo.list_articles_in_range()
    assert len(articles) == 1
    art = articles[0]
    # Unread article already has lead image cached during feed refresh!
    assert art.has_image is True
    assert art.extracted_text is None
    assert len(repo.list_article_images_meta(art.id)) == 1

    # Now open / extract on demand: should add chart.png while filtering out
    # og:image (same URL key), lead-dup-resolution.png (dHash dup), and tiny-pixel.png (<80px)
    extractor = TieredExtractor([Bs4Strategy()], min_words=20, max_chars=6000)
    updated = extract_single_article(
        art.id,
        config=cfg,
        http=http,
        extractor=extractor,
        repo=repo,
        image_processor=img_proc,
    )
    assert updated is not None
    metas = repo.list_article_images_meta(art.id)
    assert [m.source_url for m in metas] == [
        "https://example.com/lead.png?w=800",
        "https://example.com/chart.png",
    ]
    assert metas[1].alt_text == "Sales chart"
    assert metas[0].width == 240
    assert metas[0].height == 180
    repo.close()


def test_migration_0011_preserves_existing_lead_images(tmp_path: Path) -> None:
    db_path = tmp_path / "migrate.db"
    conn = sqlite3.connect(db_path)
    migrations_dir = (
        Path(__file__).resolve().parents[2] / "src" / "rss_distill" / "adapters" / "migrations"
    )
    for idx in range(1, 11):
        sql_file = next(migrations_dir.glob(f"{idx:04d}_*.sql"))
        conn.executescript(sql_file.read_text(encoding="utf-8"))
        conn.execute(f"PRAGMA user_version = {idx}")
    conn.execute("INSERT INTO feeds (url, name, category) VALUES ('https://e.com/r', 'E', 'Tech')")
    conn.execute(
        "INSERT INTO articles (feed_id, guid, canonical_url, url_hash, title, "
        "discovered_at, has_image) "
        "VALUES (1, 'g1', 'https://e.com/1', 'h1', 'T1', '2026-01-01T00:00:00Z', 1)"
    )
    conn.execute(
        "INSERT INTO article_images (article_id, source_url, content_type, data, size_bytes) "
        "VALUES (1, 'https://e.com/img.png', 'image/png', X'89504E47', 4)"
    )
    conn.commit()
    conn.close()

    repo = SqliteRepository(str(db_path))
    metas = repo.list_article_images_meta(1)
    assert len(metas) == 1
    assert metas[0].position == 0
    assert metas[0].source_url == "https://e.com/img.png"
    stored = repo.get_article_image(1)
    assert stored is not None
    assert stored.data == b"\x89PNG"
    repo.close()


def test_feed_fetch_falls_back_to_page_og_image_and_dedups_on_extract(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>No-Img RSS</title>
    <link>https://example.com</link>
    <item>
      <guid>g-page-1</guid>
      <title>Text Only Feed Item</title>
      <link>https://example.com/story-og</link>
      <description>Short summary without images</description>
    </item>
    <item>
      <guid>g-none-2</guid>
      <title>Truly No Image Item</title>
      <link>https://example.com/story-no-img</link>
      <description>No image anywhere</description>
    </item>
  </channel>
</rss>"""
    story_og_html = (
        "<html><head>"
        '<meta property="og:image" content="https://example.com/og-thumb.png">'
        "</head><body><article>"
        "<p>Long enough body " + ("word " * 140) + "</p>"
        '<img src="https://example.com/og-thumb.png">'
        '<img src="https://example.com/second.png" alt="Second">'
        "</article></body></html>"
    ).encode()
    story_no_img_html = b"<html><body><article><p>Just text.</p></article></body></html>"

    og_bytes = _make_png(240, 180, pattern="gradient")
    second_bytes = _make_png(220, 140, pattern="stripes")

    http = FakeHttpClient(
        {
            "https://example.com/rss.xml": HttpResponse(
                status_code=200,
                headers={"content-type": "application/rss+xml"},
                body=rss_xml,
                final_url="https://example.com/rss.xml",
            ),
            "https://example.com/story-og": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=story_og_html,
                final_url="https://example.com/story-og",
            ),
            "https://example.com/story-no-img": HttpResponse(
                status_code=200,
                headers={"content-type": "text/html"},
                body=story_no_img_html,
                final_url="https://example.com/story-no-img",
            ),
            "https://example.com/og-thumb.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=og_bytes,
                final_url="https://example.com/og-thumb.png",
            ),
            "https://example.com/second.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=second_bytes,
                final_url="https://example.com/second.png",
            ),
        }
    )

    cfg = AppConfig(
        reader=ReaderConfig(on_demand_processing=True, min_words=20),
        extraction=ExtractionConfig(
            strategies=["bs4"],
            fetch_images=True,
            fetch_images_on_feed_fetch=True,
            max_images_per_article=5,
            min_image_dimension=80,
        ),
        feeds=[FeedConfig(name="No-Img RSS", url="https://example.com/rss.xml", category="Tech")],
    )
    repo = SqliteRepository(str(tmp_path / "test.db"))
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    img_proc = PillowImageProcessor()

    ok, failed, new_count = fetch_stage(
        config=cfg,
        clock=clock,
        http=http,
        feed_parser=FeedparserParser(),
        repo=repo,
        force=True,
        image_processor=img_proc,
    )
    assert (ok, failed, new_count) == (1, 0, 2)

    by_guid = {a.guid: a for a in repo.list_articles_in_range()}
    assert by_guid["g-page-1"].has_image is True
    assert by_guid["g-page-1"].image_url == "https://example.com/og-thumb.png"
    assert by_guid["g-page-1"].extracted_text is None
    assert by_guid["g-none-2"].has_image is False

    # Full extraction adds second.png without duplicating og-thumb.png
    extractor = TieredExtractor([Bs4Strategy()], min_words=20, max_chars=6000)
    extract_single_article(
        by_guid["g-page-1"].id,
        config=cfg,
        http=http,
        extractor=extractor,
        repo=repo,
        image_processor=img_proc,
    )
    metas = repo.list_article_images_meta(by_guid["g-page-1"].id)
    assert [m.source_url for m in metas] == [
        "https://example.com/og-thumb.png",
        "https://example.com/second.png",
    ]
    repo.close()


def test_feed_fetch_tries_second_rss_candidate_and_skips_page_for_full_rss(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
  <channel>
    <title>Mixed Feed</title>
    <link>https://example.com</link>
    <item>
      <guid>g-bad-first</guid>
      <title>Bad First Image</title>
      <link>https://example.com/bad-first</link>
      <media:content url="https://example.com/tiny.png" medium="image" />
      <media:thumbnail url="https://example.com/good.png" />
    </item>
  </channel>
</rss>"""
    full_rss_no_img = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Full RSS</title>
    <link>https://full.example.com</link>
    <item>
      <guid>g-full-1</guid>
      <title>Full RSS Entry</title>
      <link>https://full.example.com/never-scraped</link>
      <description>Full text in RSS without images</description>
    </item>
  </channel>
</rss>"""

    http = FakeHttpClient(
        {
            "https://example.com/rss.xml": HttpResponse(
                status_code=200,
                headers={"content-type": "application/rss+xml"},
                body=rss_xml,
                final_url="https://example.com/rss.xml",
            ),
            "https://example.com/tiny.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=_make_png(16, 16),
                final_url="https://example.com/tiny.png",
            ),
            "https://example.com/good.png": HttpResponse(
                status_code=200,
                headers={"content-type": "image/png"},
                body=_make_png(200, 150, pattern="gradient"),
                final_url="https://example.com/good.png",
            ),
            "https://full.example.com/rss.xml": HttpResponse(
                status_code=200,
                headers={"content-type": "application/rss+xml"},
                body=full_rss_no_img,
                final_url="https://full.example.com/rss.xml",
            ),
            # Note: https://full.example.com/never-scraped is intentionally absent
        }
    )

    cfg = AppConfig(
        reader=ReaderConfig(on_demand_processing=True),
        extraction=ExtractionConfig(
            fetch_images=True,
            fetch_images_on_feed_fetch=True,
            min_image_dimension=80,
        ),
        feeds=[
            FeedConfig(name="Mixed Feed", url="https://example.com/rss.xml", category="Tech"),
            FeedConfig(
                name="Full RSS",
                url="https://full.example.com/rss.xml",
                category="Tech",
                full_content_in_rss=True,
            ),
        ],
    )
    repo = SqliteRepository(str(tmp_path / "test.db"))
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))

    ok, failed, new_count = fetch_stage(
        config=cfg,
        clock=clock,
        http=http,
        feed_parser=FeedparserParser(),
        repo=repo,
        force=True,
        image_processor=PillowImageProcessor(),
    )
    assert (ok, failed, new_count) == (2, 0, 2)

    by_guid = {a.guid: a for a in repo.list_articles_in_range()}
    assert by_guid["g-bad-first"].has_image is True
    assert by_guid["g-bad-first"].image_url == "https://example.com/good.png"
    assert by_guid["g-full-1"].has_image is False
    repo.close()
