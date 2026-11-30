"""Deterministic FakeLLMProvider adapter for offline demos and previews."""

from typing import TypeVar

from pydantic import BaseModel

from rss_distill.domain import LLMRequest, LLMResponse
from rss_distill.ports import LLMOutputError

T = TypeVar("T", bound=BaseModel)


class FakeLLMProvider:
    """Deterministic LLMProvider adapter registered under container.LLM_PROVIDERS['fake']."""

    name: str = "fake"

    def __init__(
        self,
        *,
        model: str = "fake-model",
        api_key_env: str = "",
        timeout_seconds: int = 10,
        responses: list[BaseModel | Exception] | None = None,
    ) -> None:
        self._model = model
        self._responses = list(responses or [])

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]:
        """Return the next scripted response or raise LLMOutputError."""
        if not self._responses:
            raise LLMOutputError("FakeLLMProvider has no scripted responses configured")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if not isinstance(item, req.output_schema):
            raise LLMOutputError(
                f"Scripted response {type(item).__name__} does not match "
                f"{req.output_schema.__name__}"
            )
        return LLMResponse(
            output=item,
            provider=self.name,
            model=self._model,
            input_tokens=10,
            output_tokens=10,
        )
