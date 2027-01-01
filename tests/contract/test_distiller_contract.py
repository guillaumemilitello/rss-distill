"""Contract tests for the Distiller port."""

from datetime import UTC, datetime

import pytest

from rss_distill.core.distillation import PassthroughDistiller
from rss_distill.domain import Article, DistillationContext, DistillationResult
from rss_distill.ports import Distiller
from tests.fakes import FakeDistiller


class DistillerContract:
    """Base contract every Distiller implementation must satisfy."""

    @pytest.fixture
    def distiller(self) -> Distiller:
        raise NotImplementedError

    def test_distill_returns_distillation_result(self, distiller: Distiller) -> None:
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        article = Article(
            id=1,
            feed_id=1,
            guid="g1",
            canonical_url="https://example.com/1",
            url_hash="h1",
            title="Test",
            summary="Summary",
            discovered_at=now,
        )
        result = distiller.distill([article], DistillationContext())
        assert isinstance(result, DistillationResult)


class TestFakeDistiller(DistillerContract):
    @pytest.fixture
    def distiller(self) -> Distiller:
        return FakeDistiller()


class TestPassthroughDistiller(DistillerContract):
    @pytest.fixture
    def distiller(self) -> Distiller:
        return PassthroughDistiller()
