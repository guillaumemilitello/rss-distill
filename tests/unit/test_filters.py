"""Unit tests for deterministic entry filters (full-day targeting)."""

from datetime import UTC, date, datetime

import pytest

from rss_distill.core.filters import (
    classify_entry,
    is_after_target_day,
    is_before_target_day,
    matches_blocked_keywords,
    matches_blocked_regex,
)


@pytest.mark.parametrize(
    ("published_at", "target", "expected_before", "expected_after"),
    [
        (None, date(2026, 11, 18), False, False),
        (datetime(2026, 11, 17, 23, 59, 59, tzinfo=UTC), date(2026, 11, 18), True, False),
        (datetime(2026, 11, 18, 0, 0, 0, tzinfo=UTC), date(2026, 11, 18), False, False),
        (datetime(2026, 11, 18, 23, 59, 59, tzinfo=UTC), date(2026, 11, 18), False, False),
        (datetime(2026, 11, 19, 0, 0, 1, tzinfo=UTC), date(2026, 11, 18), False, True),
    ],
)
def test_target_day_boundaries(
    published_at: datetime | None,
    target: date,
    expected_before: bool,
    expected_after: bool,
) -> None:
    assert is_before_target_day(published_at, target) is expected_before
    assert is_after_target_day(published_at, target) is expected_after


@pytest.mark.parametrize(
    ("title", "summary", "keywords", "expected"),
    [
        ("Normal news", "Details", ["sponsored", "promo code"], False),
        ("SPONSORED: Buy now", "Details", ["sponsored"], True),
        ("Great deal", "Use Promo Code SAVE10", ["promo code"], True),
        ("Anything", "Summary", [], False),
    ],
)
def test_matches_blocked_keywords(
    title: str, summary: str, keywords: list[str], expected: bool
) -> None:
    assert matches_blocked_keywords(title, summary, keywords) is expected


def test_classify_entry_full_day_and_filters() -> None:
    target_day = datetime(2026, 11, 18, 0, 0, tzinfo=UTC)
    assert classify_entry(
        index=0,
        bootstrapped=False,
        bootstrap_items_per_feed=3,
        published_at=datetime(2026, 11, 18, 22, 30, tzinfo=UTC),
        discovered_at=target_day,
        title="Same day late evening",
        summary="",
        blocked_keywords=[],
    ) == ("pending", None)

    assert classify_entry(
        index=3,
        bootstrapped=False,
        bootstrap_items_per_feed=3,
        published_at=datetime(2026, 11, 18, 12, 0, tzinfo=UTC),
        discovered_at=target_day,
        title="Bootstrap overflow",
        summary="",
        blocked_keywords=[],
    ) == ("ignored", "bootstrap")

    assert classify_entry(
        index=0,
        bootstrapped=True,
        bootstrap_items_per_feed=3,
        published_at=datetime(2026, 11, 17, 23, 59, tzinfo=UTC),
        discovered_at=target_day,
        title="Previous day",
        summary="",
        blocked_keywords=[],
    ) == ("ignored", "too_old")

    assert classify_entry(
        index=0,
        bootstrapped=True,
        bootstrap_items_per_feed=3,
        published_at=datetime(2026, 11, 18, 8, 0, tzinfo=UTC),
        discovered_at=target_day,
        title="Sponsored post",
        summary="",
        blocked_keywords=["sponsored"],
    ) == ("ignored", "blocked")

    assert matches_blocked_regex("Cat bites man", "", [r"\bcat\b"]) is True
    assert matches_blocked_regex("Education policy", "", [r"\bcat\b"]) is False
    assert matches_blocked_regex("Apple announces iPhone", "", [r"(?!.*Apple TV).*Apple"]) is True
    assert matches_blocked_regex("Apple TV new show", "", [r"(?!.*Apple TV).*Apple"]) is False
    assert classify_entry(
        index=0,
        bootstrapped=True,
        bootstrap_items_per_feed=3,
        published_at=datetime(2026, 11, 18, 8, 0, tzinfo=UTC),
        discovered_at=target_day,
        title="Win a free giveaway",
        summary="",
        blocked_keywords=[],
        blocked_regex=[r"\b(giveaway|sweepstakes)\b"],
    ) == ("ignored", "blocked")
