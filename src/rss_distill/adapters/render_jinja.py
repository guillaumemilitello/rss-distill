"""Jinja2 HTML renderer adapter."""

from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from rss_distill.config import AppConfig
from rss_distill.core.canonical import is_safe_http_url
from rss_distill.core.compression_validation import COMPRESS_SYSTEM, TRIAGE_SYSTEM
from rss_distill.domain import (
    ArchiveView,
    ArticlesView,
    AuthUser,
    DiagnosticsView,
    HeaderStatus,
    Issue,
    IssueView,
    ResolvedIcon,
    SettingSection,
    UserRole,
)
from rss_distill.settings_schema import SETTINGS_SECTIONS, get_config_value

_TEMPLATES_DIR = Path(__file__).parent / "templates"


def _safe_url_filter(value: str | None) -> str:
    if value and is_safe_http_url(value):
        return value
    return "#"


class JinjaRenderer:
    """Renderer implementation using Jinja2 with autoescape enabled."""

    def __init__(self, title: str = "RSS Distill") -> None:
        self._title = title
        self._env = Environment(
            loader=FileSystemLoader(str(_TEMPLATES_DIR)),
            autoescape=select_autoescape(["html", "j2"], default_for_string=True),
        )
        self._env.globals["get_config_value"] = get_config_value
        self._env.filters["safe_url"] = _safe_url_filter

    def render_issue(
        self,
        view: IssueView | None,
        *,
        issues: list[Issue] | None = None,
        max_issues_retained: int = 10,
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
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
            current_user=current_user,
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
        )

    def render_archive(self, view: ArchiveView) -> str:
        """Render the Reading view with the archive list."""
        return self.render_issue(None, issues=view.issues)

    def render_articles(
        self,
        view: ArticlesView,
        *,
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render the lazy-loaded Articles explorer page."""
        template = self._env.get_template("articles.html.j2")
        grouped: dict[str, list[object]] = {}
        for fs in view.feed_summaries:
            grouped.setdefault(fs.feed.category, []).append(fs)
        feed_groups = [
            {
                "category": cat,
                "feeds": items,
                "unread_count": sum(getattr(i, "unread_count", 0) for i in items),
                "article_count": sum(getattr(i, "article_count", 0) for i in items),
                "icon": view.group_icons.get(cat, ResolvedIcon()),
            }
            for cat, items in grouped.items()
        ]
        saved_feeds = [
            {
                "feed": feed,
                "count": view.saved_counts_by_feed[fid],
                "icon": view.feed_icons.get(fid, ResolvedIcon()),
            }
            for fid, feed in sorted(view.feeds_by_id.items(), key=lambda kv: kv[1].name.lower())
            if view.saved_counts_by_feed.get(fid, 0) > 0
        ]
        feeds_meta = {
            str(fs.feed.id): {
                "id": fs.feed.id,
                "name": fs.feed.name,
                "category": fs.feed.category,
                "article_count": fs.article_count,
                "unread_count": fs.unread_count,
                "saved_count": view.saved_counts_by_feed.get(fs.feed.id, 0),
                "last_checked_at": (
                    fs.feed.last_checked_at.isoformat() if fs.feed.last_checked_at else None
                ),
                "next_run_at": fs.next_run_at.isoformat() if fs.next_run_at else None,
                "refresh_interval_minutes": fs.refresh_interval_minutes,
                "refreshing": fs.refreshing,
                "consecutive_failures": fs.feed.consecutive_failures,
                "last_error": fs.feed.last_error,
                "icon": fs.icon.model_dump(mode="json"),
            }
            for fs in view.feed_summaries
        }
        group_icons_meta = {
            cat: icon.model_dump(mode="json") for cat, icon in view.group_icons.items()
        }
        return template.render(
            site_title=self._title,
            feed_summaries=view.feed_summaries,
            feed_groups=feed_groups,
            saved_feeds=saved_feeds,
            feeds_meta=feeds_meta,
            feed_icons=view.feed_icons,
            group_icons=view.group_icons,
            group_icons_meta=group_icons_meta,
            view_mode=view.view_mode,
            selected_category=view.selected_category,
            selected_feed_id=view.feed_id,
            from_ts=view.from_ts,
            to_ts=view.to_ts,
            preset=view.preset,
            only_unread=view.only_unread,
            show_read=view.show_read,
            show_ignored=view.show_ignored,
            sort_order=view.sort_order,
            read_since=view.read_since,
            total_unread_count=view.total_unread_count,
            saved_count=view.saved_count,
            saved_counts_by_feed=view.saved_counts_by_feed,
            show_article_preview=view.show_article_preview,
            auto_mark_read_mode=view.auto_mark_read_mode,
            auto_mark_read_delay_seconds=view.auto_mark_read_delay_seconds,
            mobile_after_mark_read=view.mobile_after_mark_read,
            share_button_action=view.share_button_action,
            config_read_only=view.config_read_only,
            header_status=header_status,
            current_user=current_user,
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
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
        feed_icons: dict[str, ResolvedIcon] | None = None,
        group_icons: dict[str, ResolvedIcon] | None = None,
        current_user: AuthUser | None = None,
        security_ctx: dict[str, Any] | None = None,
        users_ctx: dict[str, Any] | None = None,
        diagnostics_ctx: dict[str, Any] | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render the 2-pane schema-driven Settings page."""
        template = self._env.get_template("settings.html.j2")
        cat_counts: dict[str, int] = {}
        for feed in config.feeds:
            cat_counts[feed.category] = cat_counts.get(feed.category, 0) + 1
        all_cats = sorted(set(cat_counts.keys()) | set(config.group_icons.keys()), key=str.lower)
        resolved_group_icons = group_icons or {}
        group_entries = [
            {
                "category": cat,
                "feed_count": cat_counts.get(cat, 0),
                "raw_icon": config.group_icons.get(cat, ""),
                "icon": resolved_group_icons.get(cat, ResolvedIcon()),
            }
            for cat in all_cats
        ]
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
            feed_icons=feed_icons or {},
            group_entries=group_entries,
            current_user=current_user,
            security_ctx=security_ctx or {},
            users_ctx=users_ctx or {},
            diagnostics_ctx=diagnostics_ctx or {},
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
        )

    def render_diagnostics(
        self,
        view: DiagnosticsView,
        *,
        level_filter: str = "ALL",
        query: str = "",
        header_status: HeaderStatus | None = None,
        current_user: AuthUser | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render the Diagnostics page."""
        template = self._env.get_template("diagnostics.html.j2")
        return template.render(
            site_title=self._title,
            view=view,
            level_filter=level_filter,
            query=query,
            header_status=header_status,
            current_user=current_user,
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
        )

    def render_login(
        self,
        *,
        error: str | None = None,
        email: str = "",
        csrf_token: str = "",
        csp_nonce: str = "",
        passkey_available: bool = False,
    ) -> str:
        """Render the email/password login page."""
        template = self._env.get_template("login.html.j2")
        return template.render(
            site_title=self._title,
            error=error,
            email=email,
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
            passkey_available=passkey_available,
            hide_nav=True,
        )

    def render_login_totp(
        self,
        *,
        error: str | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render the 2FA TOTP verification page."""
        template = self._env.get_template("login_totp.html.j2")
        return template.render(
            site_title=self._title,
            error=error,
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
            hide_nav=True,
        )

    def render_invite_accept(
        self,
        *,
        email: str,
        role: UserRole,
        token: str,
        error: str | None = None,
        csrf_token: str = "",
        csp_nonce: str = "",
    ) -> str:
        """Render the one-time invite acceptance page."""
        template = self._env.get_template("invite_accept.html.j2")
        return template.render(
            site_title=self._title,
            email=email,
            role=role,
            token=token,
            error=error,
            csrf_token=csrf_token,
            csp_nonce=csp_nonce,
            hide_nav=True,
        )
