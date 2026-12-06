"""Pure deterministic filters for bootstrap, target calendar day, and blocked keywords/regex."""

import re
from datetime import UTC, date, datetime, timedelta

from rss_distill.domain import ArticleStatus, IgnoreReason


def is_before_target_day(published_at: datetime | None, target_date: date) -> bool:
    """Return True if published_at is on a calendar day strictly before target_date (UTC)."""
    if published_at is None:
        return False
    return published_at.astimezone(UTC).date() < target_date


def is_after_target_day(published_at: datetime | None, target_date: date) -> bool:
    """Return True if published_at is on a calendar day strictly after target_date (UTC)."""
    if published_at is None:
        return False
    return published_at.astimezone(UTC).date() > target_date


def matches_blocked_keywords(
    title: str,
    summary: str,
    blocked_keywords: list[str],
) -> bool:
    """Return True if any blocked keyword appears (case-insensitive) in title or summary."""
    if not blocked_keywords:
        return False
    haystack = f"{title}\n{summary}".lower()
    return any(kw.lower() in haystack for kw in blocked_keywords if kw)


def matches_blocked_regex(
    title: str,
    summary: str,
    blocked_regex: list[str],
) -> bool:
    """Return True if any blocked_regex pattern matches (case-insensitive) title or summary."""
    if not blocked_regex:
        return False
    haystack = f"{title}\n{summary}"
    return any(re.search(pat, haystack, re.IGNORECASE) for pat in blocked_regex if pat)


def matches_title_blocked_regex(
    title: str,
    blocked_regex: list[str],
) -> bool:
    """Return True if any per-feed regex pattern matches (case-insensitive) the RSS title."""
    if not blocked_regex:
        return False
    return any(re.search(pat, title, re.IGNORECASE) for pat in blocked_regex if pat)


def classify_entry(
    *,
    index: int,
    bootstrapped: bool,
    bootstrap_items_per_feed: int,
    published_at: datetime | None,
    discovered_at: datetime,
    title: str,
    summary: str,
    blocked_keywords: list[str],
    blocked_regex: list[str] | None = None,
    title_blocked_regex: list[str] | None = None,
    max_age_hours: int | None = None,
) -> tuple[ArticleStatus, IgnoreReason | None]:
    """Determine initial status and ignore_reason for a feed entry."""
    target_date = discovered_at.astimezone(UTC).date()
    if max_age_hours is not None:
        if published_at is not None and (discovered_at - published_at) > timedelta(
            hours=max_age_hours
        ):
            return "ignored", "too_old"
    elif is_before_target_day(published_at, target_date):
        return "ignored", "too_old"
    if not bootstrapped and index >= bootstrap_items_per_feed:
        return "ignored", "bootstrap"
    if (
        matches_blocked_keywords(title, summary, blocked_keywords)
        or matches_blocked_regex(title, summary, blocked_regex or [])
        or matches_title_blocked_regex(title, title_blocked_regex or [])
    ):
        return "ignored", "blocked"
    return "pending", None
