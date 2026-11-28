"""Jinja2 HTML renderer adapter."""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from less_news.config import AppConfig
from less_news.core.compression_validation import COMPRESS_SYSTEM, TRIAGE_SYSTEM
from less_news.domain import (
    ArchiveView,
    ArticlesView,
    DiagnosticsView,
    HeaderStatus,
    Issue,
    IssueView,
    SettingSection,
    StageStat,
)
from less_news.settings_schema import SETTINGS_SECTIONS, get_config_value

_TEMPLATES_DIR = Path(__file__).parent / "templates"


class JinjaRenderer:
    """Renderer implementation using Jinja2 with autoescape enabled."""

    def __init__(self, title: str = "Less News") -> None:
        self._title = title
        self._env = Environment(
            loader=FileSystemLoader(str(_TEMPLATES_DIR)),
            autoescape=select_autoescape(["html", "j2"], default_for_string=True),
        )
        self._env.globals["get_config_value"] = get_config_value

    def render_issue(
        self,
        view: IssueView | None,
        *,
        issues: list[Issue] | None = None,
        max_issues_retained: int = 10,
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render the 2-pane Reading page (issue sidebar + selected Issue)."""
        template = self._env.get_template("issue.html.j2")
        issue_list = issues if issues is not None else ([view.issue] if view else [])
        return template.render(
            site_title=self._title,
            issue=view.issue if view else None,
            stories=view.stories if view else [],
            articles_by_id=view.articles_by_id if view else {},
            feeds_by_id=view.feeds_by_id if view else {},
            issues=issue_list,
            max_issues_retained=max_issues_retained,
            header_status=header_status,
        )

    def render_archive(self, view: ArchiveView) -> str:
        """Render the Reading view with the archive list."""
        return self.render_issue(None, issues=view.issues)

    def render_reading(
        self,
        view: ArticlesView,
        *,
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render the all-articles Reading page."""
        template = self._env.get_template("reading.html.j2")
        return template.render(
            site_title=self._title,
            articles=view.articles,
            feeds_by_id=view.feeds_by_id,
            header_status=header_status,
        )

    def render_articles(
        self,
        view: ArticlesView,
        *,
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render the lazy-loaded Articles explorer page."""
        template = self._env.get_template("articles.html.j2")
        return template.render(
            site_title=self._title,
            feed_summaries=view.feed_summaries,
            from_ts=view.from_ts,
            to_ts=view.to_ts,
            preset=view.preset,
            header_status=header_status,
        )

    def render_processing(
        self,
        stages: list[StageStat],
        *,
        message: str | None = None,
        latest_issue_id: int | None = None,
        is_running: bool = False,
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render the vertical Processing pipeline page."""
        template = self._env.get_template("processing.html.j2")
        return template.render(
            site_title=self._title,
            stages=stages,
            message=message,
            latest_issue_id=latest_issue_id,
            is_running=is_running,
            header_status=header_status,
        )

    def render_settings(
        self,
        config: AppConfig,
        *,
        section: str = "feeds",
        sections: list[SettingSection] | None = None,
        message: str | None = None,
        error: str | None = None,
        backups: list[str] | None = None,
        read_only: bool = False,
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render the 2-pane schema-driven Settings page."""
        template = self._env.get_template("settings.html.j2")
        return template.render(
            site_title=config.reader.title,
            config=config,
            section=section,
            sections=sections if sections is not None else list(SETTINGS_SECTIONS),
            message=message,
            error=error,
            backups=backups or [],
            read_only=read_only,
            default_triage_prompt=TRIAGE_SYSTEM,
            default_compress_prompt=COMPRESS_SYSTEM,
            header_status=header_status,
        )

    def render_diagnostics(
        self,
        view: DiagnosticsView,
        *,
        level_filter: str = "ALL",
        query: str = "",
        header_status: HeaderStatus | None = None,
    ) -> str:
        """Render the NAS Diagnostics page."""
        template = self._env.get_template("diagnostics.html.j2")
        return template.render(
            site_title=self._title,
            view=view,
            level_filter=level_filter,
            query=query,
            header_status=header_status,
        )

    def render_login(self, *, error: str | None = None) -> str:
        """Render the zero-JS token login page for non-loopback deployments."""
        template = self._env.get_template("login.html.j2")
        return template.render(site_title=self._title, error=error)
