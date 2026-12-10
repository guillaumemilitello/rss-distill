"""Contract tests for the Renderer port."""

from datetime import UTC, datetime

import pytest

from rss_distill.adapters.render_jinja import JinjaRenderer
from rss_distill.config import AppConfig, FeedConfig
from rss_distill.domain import (
    ArchiveView,
    ArticlesView,
    Feed,
    FeedArticleSummary,
    Issue,
    IssueView,
    ResolvedIcon,
)
from rss_distill.ports import Renderer
from tests.fakes import FakeRenderer


class RendererContract:
    """Base contract every Renderer implementation must satisfy."""

    @pytest.fixture
    def renderer(self) -> Renderer:
        raise NotImplementedError

    def test_render_issue_and_archive(self, renderer: Renderer) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        issue = Issue(
            id=1,
            run_id=1,
            created_at=now,
            story_count=0,
            provider="fake",
            model="fake-model",
            prompt_version="v1",
            input_tokens=0,
            output_tokens=0,
        )
        issue_html = renderer.render_issue(IssueView(issue=issue, stories=[], articles_by_id={}))
        archive_html = renderer.render_archive(ArchiveView(issues=[issue]))
        assert "<html" in issue_html.lower()
        assert "<html" in archive_html.lower()

    def test_render_articles_and_settings_with_icons(self, renderer: Renderer) -> None:
        feed = Feed(id=1, url="https://example.com/rss", name="Example", category="Tech")
        feed_icon = ResolvedIcon(kind="emoji", value="🚀", source="override")
        group_icon = ResolvedIcon(
            kind="image", value="/api/icons/upload:0123456789abcdef", source="override"
        )
        articles_html = renderer.render_articles(
            ArticlesView(
                feeds_by_id={1: feed},
                feed_summaries=[FeedArticleSummary(feed=feed, icon=feed_icon)],
                feed_icons={1: feed_icon},
                group_icons={"Tech": group_icon},
            )
        )
        cfg = AppConfig(
            feeds=[
                FeedConfig(
                    name="Example", url="https://example.com/rss", category="Tech", icon="🚀"
                )
            ],
            group_icons={"Tech": "upload:0123456789abcdef"},
        )
        settings_html = renderer.render_settings(
            cfg,
            feed_icons={"https://example.com/rss": feed_icon},
            group_icons={"Tech": group_icon},
        )
        assert "<html" in articles_html.lower()
        assert "<html" in settings_html.lower()


class TestFakeRenderer(RendererContract):
    @pytest.fixture
    def renderer(self) -> Renderer:
        return FakeRenderer()


class TestJinjaRenderer(RendererContract):
    @pytest.fixture
    def renderer(self) -> Renderer:
        return JinjaRenderer()
