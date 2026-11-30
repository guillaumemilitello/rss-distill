"""Pure title-shingle deduplicator."""

import re

from rss_distill.domain import Article, DedupeResult

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")


def _word_shingles(title: str, n: int = 3) -> set[str]:
    normalized = _NON_ALNUM_RE.sub(" ", title.lower()).split()
    if not normalized:
        return set()
    if len(normalized) < n:
        return {" ".join(normalized)}
    return {" ".join(normalized[i : i + n]) for i in range(len(normalized) - n + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class ShingleDeduplicator:
    """Deduplicates articles using word 3-gram Jaccard similarity on normalized titles."""

    def __init__(self, threshold: float = 0.6) -> None:
        self._threshold = threshold

    def dedupe(self, candidates: list[Article], recent: list[Article]) -> DedupeResult:
        """Group similar candidates and flag repeats against recent delivered articles."""
        recent_shingles = [_word_shingles(a.title) for a in recent]
        repeat_ids: list[int] = []
        survivors: list[tuple[Article, set[str]]] = []

        for cand in candidates:
            shingles = _word_shingles(cand.title)
            if any(_jaccard(shingles, r_sh) >= self._threshold for r_sh in recent_shingles):
                repeat_ids.append(cand.id)
            else:
                survivors.append((cand, shingles))

        groups: list[list[int]] = []
        group_shingles: list[set[str]] = []
        for cand, shingles in survivors:
            placed = False
            for idx, g_sh in enumerate(group_shingles):
                if _jaccard(shingles, g_sh) >= self._threshold:
                    groups[idx].append(cand.id)
                    placed = True
                    break
            if not placed:
                groups.append([cand.id])
                group_shingles.append(shingles)

        return DedupeResult(groups=groups, repeat_ids=repeat_ids)
