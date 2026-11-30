"""Contract tests for the Renderer port."""

from datetime import UTC, datetime

import pytest

from rss_distill.adapters.render_jinja import JinjaRenderer
from rss_distill.domain import ArchiveView, Issue, IssueView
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


class TestFakeRenderer(RendererContract):
    @pytest.fixture
    def renderer(self) -> Renderer:
        return FakeRenderer()


class TestJinjaRenderer(RendererContract):
    @pytest.fixture
    def renderer(self) -> Renderer:
        return JinjaRenderer()
