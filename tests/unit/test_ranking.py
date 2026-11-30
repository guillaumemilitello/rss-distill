"""Unit tests for 4-tier TopicRanker (always, more, less, never)."""

from datetime import UTC, datetime

from rss_distill.core.ranking import TopicRanker
from rss_distill.domain import Article, Feed


def _art(aid: int, feed_id: int, title: str) -> Article:
    return Article(
        id=aid,
        feed_id=feed_id,
        guid=f"g{aid}",
        canonical_url=f"https://example.com/{aid}",
        url_hash=f"h{aid}",
        title=title,
        discovered_at=datetime(2026, 11, 21, 12, 0, tzinfo=UTC),
    )


def test_topic_ranker_four_tiers_always_more_less_never() -> None:
    feeds = {
        1: Feed(id=1, url="https://a.example/rss", name="Feed A", category="Tech"),
        2: Feed(id=2, url="https://b.example/rss", name="Feed B", category="Tech"),
        3: Feed(id=3, url="https://c.example/rss", name="Feed C", category="Motorsport"),
    }
    articles = [
        _art(1, 1, "Minor celebrity gossip gadget update"),  # matches 'less' -> quick_hit at bottom
        _art(2, 1, "OpenAI launches new model"),  # 2 sources + 'more' -> lead
        _art(3, 2, "OpenAI releases new model today"),
        _art(4, 1, "Security CVE-2026 critical patch"),  # matches 'always' -> pinned #1 lead
        _art(5, 1, "Sponsored daily deals on cables"),  # matches 'never' -> dropped/blocked
        _art(6, 1, "Standard neutral tech article"),  # no match -> brief
        _art(7, 3, "Formula 1 qualifying results"),  # matches 'more' -> lead in Motorsport
    ]
    ranker = TopicRanker(
        always_weight=100.0,
        coverage_weight=3.0,
        more_weight=2.0,
        less_weight=1.5,
        lead_score_threshold=3.0,
        always_regex=[r"CVE-2026"],
        more_regex=[r"Formula 1", r"\bOpenAI\b"],
        less_regex=[r"gossip"],
        never_regex=[r"daily deals"],
    )
    briefing = ranker.rank(articles, [[1], [2, 3], [4], [5], [6], [7]], feeds)

    # 'never' article 5 is blocked and excluded from categories
    assert briefing.blocked_article_ids == [5]
    assert set(briefing.by_category.keys()) == {"Tech", "Motorsport"}

    tech = briefing.by_category["Tech"]
    # Order in Tech: 1) always [4], 2) multi+more [2,3], 3) brief [6], 4) less [1]
    assert [t.article_ids for t in tech] == [[4], [2, 3], [6], [1]]
    assert tech[0].tier == "lead"
    assert tech[0].matched_always == ["CVE-2026"]
    assert tech[0].score == 101.0

    assert tech[1].tier == "lead"
    assert tech[1].matched_more == [r"\bOpenAI\b"]
    assert tech[1].score == 6.0

    assert tech[2].tier == "brief"
    assert tech[2].score == 1.0

    assert tech[3].tier == "quick_hit"
    assert tech[3].matched_less == ["gossip"]
    assert tech[3].score == -0.5

    moto = briefing.by_category["Motorsport"]
    assert moto[0].article_ids == [7]
    assert moto[0].tier == "lead"
    assert moto[0].score == 3.0
