"""Unit tests for LLM decorators and ConfigModelRouter."""

import pytest
from pydantic import BaseModel, ConfigDict

from rss_distill.adapters.llm_decorators import (
    BudgetGuardProvider,
    ConfigModelRouter,
    DailyTokenTracker,
    FallbackChainProvider,
    RetryingProvider,
)
from rss_distill.domain import LLMRequest
from rss_distill.ports import (
    LLMAuthError,
    LLMBudgetExceeded,
    LLMOutputError,
    LLMRateLimitError,
)
from tests.fakes import FakeLLMProvider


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

    with pytest.raises(LLMBudgetExceeded):
        router.for_task("compress").generate(_req())
