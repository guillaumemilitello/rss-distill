"""Pure deterministic 4-tier topic ranking (always, more, less, never) using regex."""

import re

from rss_distill.domain import Article, Feed, RankedBriefing, RankedTopic, TopicTier


def _find_regex_matches(cluster_articles: list[Article], patterns: list[str]) -> list[str]:
    if not patterns:
        return []
    haystack = " ".join(f"{a.title} {a.summary}" for a in cluster_articles)
    return [pat for pat in patterns if pat and re.search(pat, haystack, re.IGNORECASE)]


class TopicRanker:
    """Scores and ranks topic clusters per feed category using 4-tier regex rules."""

    def __init__(
        self,
        *,
        always_weight: float = 100.0,
        coverage_weight: float = 3.0,
        more_weight: float = 2.0,
        less_weight: float = 1.5,
        lead_score_threshold: float = 3.0,
        always_regex: list[str] | None = None,
        more_regex: list[str] | None = None,
        less_regex: list[str] | None = None,
        never_regex: list[str] | None = None,
    ) -> None:
        self._always_weight = always_weight
        self._coverage_weight = coverage_weight
        self._more_weight = more_weight
        self._less_weight = less_weight
        self._lead_score_threshold = lead_score_threshold
        self._always_rx = [p for p in (always_regex or []) if p]
        self._more_rx = [p for p in (more_regex or []) if p]
        self._less_rx = [p for p in (less_regex or []) if p]
        self._never_rx = [p for p in (never_regex or []) if p]

    def _is_never(self, article: Article) -> bool:
        if not self._never_rx:
            return False
        haystack = f"{article.title}\n{article.summary}"
        return any(re.search(pat, haystack, re.IGNORECASE) for pat in self._never_rx)

    def rank(
        self,
        articles: list[Article],
        dedupe_groups: list[list[int]],
        feeds_by_id: dict[int, Feed],
    ) -> RankedBriefing:
        """Filter 'never' items, group by feed category, score 'always'/'more'/'less', and sort."""
        blocked_ids: list[int] = []
        allowed_articles: list[Article] = []
        for art in articles:
            if self._is_never(art):
                blocked_ids.append(art.id)
            else:
                allowed_articles.append(art)

        by_id = {a.id: a for a in allowed_articles}
        group_index: dict[int, int] = {}
        for g_idx, group in enumerate(dedupe_groups):
            for aid in group:
                if aid in by_id:
                    group_index[aid] = g_idx

        by_cat_clusters: dict[str, dict[int, list[int]]] = {}
        for idx, art in enumerate(allowed_articles):
            feed = feeds_by_id.get(art.feed_id)
            category = feed.category if feed is not None else "General"
            cluster_key = group_index.get(art.id, -(idx + 1))
            by_cat_clusters.setdefault(category, {}).setdefault(cluster_key, []).append(art.id)

        ranked_by_category: dict[str, list[RankedTopic]] = {}
        for category, clusters in by_cat_clusters.items():
            topics: list[RankedTopic] = []
            for aid_list in clusters.values():
                cluster_articles = [by_id[aid] for aid in aid_list if aid in by_id]
                m_always = _find_regex_matches(cluster_articles, self._always_rx)
                m_more = _find_regex_matches(cluster_articles, self._more_rx)
                m_less = _find_regex_matches(cluster_articles, self._less_rx)

                coverage_bonus = max(0, len(aid_list) - 1) * self._coverage_weight
                always_bonus = len(m_always) * self._always_weight
                more_bonus = len(m_more) * self._more_weight
                less_penalty = 0.0 if m_always else len(m_less) * self._less_weight
                score = 1.0 + coverage_bonus + always_bonus + more_bonus - less_penalty

                if m_always or len(aid_list) > 1 or score >= self._lead_score_threshold:
                    tier: TopicTier = "lead"
                elif m_less or score < 1.0:
                    tier = "quick_hit"
                else:
                    tier = "brief"

                topics.append(
                    RankedTopic(
                        category=category,
                        article_ids=aid_list,
                        score=score,
                        matched_always=m_always,
                        matched_more=m_more,
                        matched_less=m_less,
                        matched_interests=[*m_always, *m_more],
                        tier=tier,
                    )
                )
            topics.sort(
                key=lambda t: (
                    0 if t.matched_always else 1,
                    -t.score,
                    -len(t.article_ids),
                    t.article_ids[0],
                )
            )
            ranked_by_category[category] = topics

        return RankedBriefing(
            by_category=ranked_by_category,
            blocked_article_ids=blocked_ids,
        )
