"""Unit tests for operational CLI helpers and subcommands."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rss_distill.adapters.feed_feedparser import FeedparserParser
from rss_distill.adapters.render_jinja import JinjaRenderer
from rss_distill.cli import main
from rss_distill.config import AppConfig, FeedConfig, PricingConfig
from rss_distill.domain import HttpResponse, NewArticle
from rss_distill.ops import (
    check_feeds,
    format_status_report,
    prune_old_article_text,
    render_preview_from_fixtures,
)
from rss_distill.ports import HttpError
from tests.fakes import FakeHttpClient, FakeRepository, FixedClock


def test_check_feeds_reports_ok_and_fail_without_db_writes() -> None:
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
    <item><title>A</title><link>https://example.com/a</link><guid>1</guid></item>
    </channel></rss>"""
    cfg = AppConfig(
        feeds=[
            FeedConfig(name="Good", url="https://example.com/good.xml", category="Tech"),
            FeedConfig(name="Bad", url="https://example.com/bad.xml", category="Tech"),
        ]
    )
    http = FakeHttpClient(
        {
            "https://example.com/good.xml": HttpResponse(
                status_code=200, headers={}, body=rss, final_url="https://example.com/good.xml"
            ),
            "https://example.com/bad.xml": HttpError("timeout"),
        }
    )
    code, lines = check_feeds(cfg, http, FeedparserParser())
    assert code == 1
    assert "[OK] Good" in lines[0]
    assert "[FAIL] Bad" in lines[1]


def test_format_status_report_includes_cost_and_counts() -> None:
    clock = FixedClock(datetime(2026, 2, 1, 12, 0, tzinfo=UTC))
    repo = FakeRepository()
    run = repo.create_run("cli", clock.now())
    repo.create_issue(
        run_id=run.id,
        created_at=clock.now(),
        stories=[],
        provider="gemini",
        model="gemini-4-hydrogen",
        prompt_version="v1",
        input_tokens=1_000_000,
        output_tokens=500_000,
    )
    repo.finish_run(
        run.id,
        finished_at=clock.now(),
        status="ok",
        feeds_ok=1,
        feeds_failed=0,
        new_articles=0,
        llm_input_tokens=1_000_000,
        error=None,
    )
    cfg = AppConfig(
        llm={
            "pricing_per_million": {
                "gemini-4-hydrogen": PricingConfig(input=1.0, output=2.0),
            }
        }
    )
    report = format_status_report(cfg, repo, clock)
    assert "gemini-4-hydrogen" in report
    assert "$2.0000" in report


def test_prune_old_article_text_and_preview_fixtures(tmp_path: Path) -> None:
    clock = FixedClock(datetime(2026, 2, 10, 12, 0, tzinfo=UTC))
    repo = FakeRepository()
    feed = repo.upsert_feed("https://example.com/rss", "Ex", "Tech")
    [art] = repo.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g1",
                canonical_url="https://example.com/1",
                url_hash="h1",
                title="Old",
                discovered_at=clock.now() - timedelta(days=40),
            )
        ]
    )
    repo.update_article_extraction(
        art.id, extracted_text="Long body", extraction_method="bs4", attempts=1
    )
    pruned_art, _pruned_runs = prune_old_article_text(repo, clock, days=30)
    assert pruned_art == 1
    assert repo.list_pending_articles(10)[0].extracted_text is None

    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "sample.json").write_text(
        json.dumps([{"title": "Preview Story", "summary": "Short summary"}]),
        encoding="utf-8",
    )
    out = render_preview_from_fixtures(
        fixtures,
        provider="fake",
        config=AppConfig(),
        renderer=JinjaRenderer(),
        clock=clock,
        output_path=tmp_path / "out.html",
    )
    assert out.exists()
    assert "Preview Story" in out.read_text(encoding="utf-8")


def test_cli_status_prune_preview_and_non_loopback_serve(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    db_path = (tmp_path / "cli.db").as_posix()
    cfg_path.write_text(f"server:\n  db_path: '{db_path}'\nfeeds: []\n", encoding="utf-8")

    assert main(["status", "--config", str(cfg_path)]) == 0
    assert main(["prune", "--config", str(cfg_path), "--days", "30"]) == 0

    fixtures = tmp_path / "fx"
    fixtures.mkdir()
    (fixtures / "a.json").write_text(json.dumps([{"title": "T1"}]), encoding="utf-8")
    out_html = tmp_path / "preview.html"
    assert (
        main(
            [
                "preview",
                "--config",
                str(cfg_path),
                "--fixtures",
                str(fixtures),
                "--output",
                str(out_html),
            ]
        )
        == 0
    )
    assert out_html.exists()

    non_loopback_cfg = tmp_path / "remote.yaml"
    non_loopback_cfg.write_text("server:\n  host: '0.0.0.0'\nfeeds: []\n", encoding="utf-8")
    assert main(["serve", "--config", str(non_loopback_cfg)]) == 1
