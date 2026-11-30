"""Composable LLMProvider decorators and ConfigModelRouter."""

import logging
import time
from collections.abc import Callable
from typing import TypeVar

from pydantic import BaseModel

from rss_distill.domain import LLMRequest, LLMResponse, LLMTask
from rss_distill.ports import (
    LLMAuthError,
    LLMBudgetExceeded,
    LLMError,
    LLMProvider,
    LLMRateLimitError,
    LLMUnavailableError,
)

T = TypeVar("T", bound=BaseModel)
logger = logging.getLogger(__name__)


class DailyTokenTracker:
    """Shared in-memory daily input token counter."""

    def __init__(self) -> None:
        self.input_tokens: int = 0

    def add(self, tokens: int) -> None:
        """Record input tokens used."""
        self.input_tokens += max(0, tokens)


class BudgetGuardProvider:
    """Decorator enforcing a shared daily input token budget."""

    def __init__(
        self,
        inner: LLMProvider,
        *,
        tracker: DailyTokenTracker,
        max_input_tokens_per_day: int,
    ) -> None:
        self._inner = inner
        self._tracker = tracker
        self._max_tokens = max_input_tokens_per_day
        self.name = inner.name

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]:
        """Reject call if daily budget is exhausted, otherwise delegate and record tokens."""
        if self._max_tokens > 0 and self._tracker.input_tokens >= self._max_tokens:
            raise LLMBudgetExceeded(
                f"Daily input token budget ({self._max_tokens}) exceeded "
                f"(used {self._tracker.input_tokens})"
            )
        resp = self._inner.generate(req)
        self._tracker.add(resp.input_tokens)
        return resp


class RetryingProvider:
    """Decorator retrying transient rate-limit and availability errors."""

    def __init__(
        self,
        inner: LLMProvider,
        *,
        attempts: int = 3,
        base_delay: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._inner = inner
        self._attempts = max(1, attempts)
        self._base_delay = base_delay
        self._sleep = sleep_fn
        self.name = inner.name

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]:
        """Retry on LLMRateLimitError / LLMUnavailableError with exponential backoff."""
        last_exc: Exception | None = None
        for attempt in range(self._attempts):
            try:
                return self._inner.generate(req)
            except (LLMRateLimitError, LLMUnavailableError) as exc:
                last_exc = exc
                if attempt + 1 < self._attempts:
                    delay = self._base_delay * (2**attempt)
                    logger.warning(
                        "stage=llm_retry task=%s provider=%s attempt=%d/%d delay=%.1fs error=%r",
                        req.task,
                        self.name,
                        attempt + 1,
                        self._attempts,
                        delay,
                        str(exc),
                    )
                    self._sleep(delay)
        if last_exc is None:
            raise RuntimeError("RetryingProvider executed zero attempts")
        raise last_exc


class FallbackChainProvider:
    """Decorator walking an ordered list of providers on non-auth errors."""

    def __init__(self, providers: list[LLMProvider]) -> None:
        if not providers:
            raise ValueError("FallbackChainProvider requires at least one provider")
        self._providers = providers
        self.name = providers[0].name

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]:
        """Try each provider in order; re-raise immediately on LLMAuthError."""
        last_exc: Exception | None = None
        for idx, provider in enumerate(self._providers):
            try:
                return provider.generate(req)
            except LLMAuthError:
                raise
            except LLMError as exc:
                last_exc = exc
                if idx + 1 < len(self._providers):
                    logger.warning(
                        "stage=llm_fallback task=%s failed_provider=%s next_index=%d error=%r",
                        req.task,
                        provider.name,
                        idx + 1,
                        str(exc),
                    )
        if last_exc is None:
            raise RuntimeError("FallbackChainProvider executed zero providers")
        raise last_exc


class ConfigModelRouter:
    """ModelRouter built from configured task -> provider chains."""

    def __init__(self, routes: dict[LLMTask, LLMProvider]) -> None:
        self._routes = routes

    def for_task(self, task: LLMTask) -> LLMProvider:
        """Return the wrapped provider chain for the given task."""
        if task not in self._routes:
            raise KeyError(f"No route configured for LLM task '{task}'")
        return self._routes[task]
