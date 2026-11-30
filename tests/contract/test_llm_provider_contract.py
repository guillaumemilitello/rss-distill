"""Contract tests for the LLMProvider port."""

from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors as genai_errors
from pydantic import BaseModel, ConfigDict

from rss_distill.adapters.llm_fake import FakeLLMProvider as AdapterFakeLLMProvider
from rss_distill.adapters.llm_gemini import GeminiProvider
from rss_distill.domain import LLMRequest, LLMResponse
from rss_distill.ports import LLMOutputError, LLMProvider, LLMRateLimitError
from tests.fakes import FakeLLMProvider


class _SampleOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    answer: str


class LLMProviderContract:
    """Base contract every LLMProvider implementation must satisfy."""

    @pytest.fixture
    def provider(self) -> LLMProvider:
        raise NotImplementedError

    @pytest.fixture
    def invalid_output_provider(self) -> LLMProvider:
        raise NotImplementedError

    @pytest.fixture
    def rate_limited_provider(self) -> LLMProvider:
        raise NotImplementedError

    def test_returns_validated_schema_instance(self, provider: LLMProvider) -> None:
        req: LLMRequest[_SampleOutput] = LLMRequest(
            task="compress",
            system="sys",
            user="usr",
            output_schema=_SampleOutput,
        )
        resp = provider.generate(req)
        assert isinstance(resp, LLMResponse)
        assert isinstance(resp.output, _SampleOutput)
        assert resp.input_tokens >= 0
        assert resp.output_tokens >= 0

    def test_invalid_output_raises_llm_output_error(
        self, invalid_output_provider: LLMProvider
    ) -> None:
        req: LLMRequest[_SampleOutput] = LLMRequest(
            task="compress",
            system="sys",
            user="usr",
            output_schema=_SampleOutput,
        )
        with pytest.raises(LLMOutputError):
            invalid_output_provider.generate(req)

    def test_rate_limit_raises_llm_rate_limit_error(
        self, rate_limited_provider: LLMProvider
    ) -> None:
        req: LLMRequest[_SampleOutput] = LLMRequest(
            task="compress",
            system="sys",
            user="usr",
            output_schema=_SampleOutput,
        )
        with pytest.raises(LLMRateLimitError):
            rate_limited_provider.generate(req)


class TestFakeLLMProvider(LLMProviderContract):
    @pytest.fixture
    def provider(self) -> LLMProvider:
        return FakeLLMProvider([_SampleOutput(answer="ok")])

    @pytest.fixture
    def invalid_output_provider(self) -> LLMProvider:
        return FakeLLMProvider([LLMOutputError("bad json")])

    @pytest.fixture
    def rate_limited_provider(self) -> LLMProvider:
        return FakeLLMProvider([LLMRateLimitError("429")])


class _StubModels:
    def __init__(self, result: Any) -> None:
        self._result = result

    def generate_content(self, **kwargs: Any) -> Any:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _StubGenaiClient:
    def __init__(self, result: Any) -> None:
        self.models = _StubModels(result)


class TestGeminiProvider(LLMProviderContract):
    @pytest.fixture
    def provider(self) -> LLMProvider:
        resp = SimpleNamespace(
            text='{"answer": "ok"}',
            usage_metadata=SimpleNamespace(prompt_token_count=12, candidates_token_count=4),
        )
        return GeminiProvider(
            model="test-model",
            thinking_level="low",
            thinking_budget=256,
            client=_StubGenaiClient(resp),
        )

    @pytest.fixture
    def invalid_output_provider(self) -> LLMProvider:
        resp = SimpleNamespace(text="not json", usage_metadata=None)
        return GeminiProvider(
            model="test-model",
            thinking_level="low",
            thinking_budget=256,
            client=_StubGenaiClient(resp),
        )

    @pytest.fixture
    def rate_limited_provider(self) -> LLMProvider:
        err = genai_errors.APIError(429, {"error": {"message": "rate limit"}})
        return GeminiProvider(model="test-model", client=_StubGenaiClient(err))


class TestAdapterFakeLLMProvider(LLMProviderContract):
    @pytest.fixture
    def provider(self) -> LLMProvider:
        return AdapterFakeLLMProvider(responses=[_SampleOutput(answer="ok")])

    @pytest.fixture
    def invalid_output_provider(self) -> LLMProvider:
        return AdapterFakeLLMProvider(responses=[])

    @pytest.fixture
    def rate_limited_provider(self) -> LLMProvider:
        return AdapterFakeLLMProvider(responses=[LLMRateLimitError("429")])
