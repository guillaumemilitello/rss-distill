"""Unit tests for LLM decorators and ConfigModelRouter."""

from datetime import UTC, datetime

import pytest
from pydantic import BaseModel, ConfigDict

from rss_distill.adapters.llm_decorators import (
    BudgetGuardProvider,
    ConfigModelRouter,
    DailyTokenTracker,
    FallbackChainProvider,
    RepositoryTokenTracker,
    RetryingProvider,
)
from rss_distill.domain import LLMRequest
from rss_distill.ports import (
    LLMAuthError,
    LLMBudgetExceeded,
    LLMOutputError,
    LLMRateLimitError,
)
from tests.fakes import FakeLLMProvider, FakeRepository, FixedClock


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ok: bool


def _req() -> LLMRequest[_Out]:
    return LLMRequest(task="compress", system="s", user="u", output_schema=_Out)


def test_retrying_provider_retries_rate_limit() -> None:
    inner = FakeLLMProvider([LLMRateLimitError("429"), _Out(ok=True)])
    provider = RetryingProvider(inner, attempts=3, base_delay=0.0, sleep_fn=lambda _: None)
    resp = provider.generate(_req())
    assert resp.output.ok is True
    assert len(inner.calls) == 2


def test_fallback_chain_falls_back_on_output_error_but_not_auth() -> None:
    p1 = FakeLLMProvider([LLMOutputError("bad json")])
    p2 = FakeLLMProvider([_Out(ok=True)], model="fallback")
    chain = FallbackChainProvider([p1, p2])
    resp = chain.generate(_req())
    assert resp.model == "fallback"

    auth_chain = FallbackChainProvider([FakeLLMProvider([LLMAuthError("401")]), p2])
    with pytest.raises(LLMAuthError):
        auth_chain.generate(_req())


def test_budget_guard_and_router() -> None:
    tracker = DailyTokenTracker()
    inner = FakeLLMProvider([_Out(ok=True), _Out(ok=True)])
    guarded = BudgetGuardProvider(inner, tracker=tracker, max_input_tokens_per_day=10)
    router = ConfigModelRouter({"compress": guarded})

    router.for_task("compress").generate(_req())
    assert tracker.input_tokens == 10
    assert tracker.get_input_tokens() == 10

    with pytest.raises(LLMBudgetExceeded):
        router.for_task("compress").generate(_req())


def test_repository_token_tracker_persists_and_resets_by_utc_day() -> None:
    repo = FakeRepository()
    clock = FixedClock(datetime(2026, 4, 1, 23, 50, tzinfo=UTC))
    tracker1 = RepositoryTokenTracker(repo, clock)
    guarded1 = BudgetGuardProvider(
        FakeLLMProvider([_Out(ok=True)]),
        tracker=tracker1,
        max_input_tokens_per_day=10,
    )
    guarded1.generate(_req())
    assert tracker1.get_input_tokens() == 10

    # New tracker instance on the same day sees the persisted budget exhaustion
    tracker2 = RepositoryTokenTracker(repo, clock)
    guarded2 = BudgetGuardProvider(
        FakeLLMProvider([_Out(ok=True)]),
        tracker=tracker2,
        max_input_tokens_per_day=10,
    )
    with pytest.raises(LLMBudgetExceeded):
        guarded2.generate(_req())

    # Advancing into the next UTC day resets the daily budget
    clock.advance(minutes=20)
    assert tracker2.get_input_tokens() == 0
    resp = guarded2.generate(_req())
    assert resp.output.ok is True
