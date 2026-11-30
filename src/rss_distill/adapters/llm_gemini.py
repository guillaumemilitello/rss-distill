"""GeminiProvider adapter using google-genai."""

import logging
import os
import time
from typing import Any, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from pydantic import BaseModel, ValidationError

from rss_distill.domain import LLMRequest, LLMResponse
from rss_distill.ports import (
    LLMAuthError,
    LLMOutputError,
    LLMRateLimitError,
    LLMRequestError,
    LLMUnavailableError,
)

T = TypeVar("T", bound=BaseModel)
logger = logging.getLogger(__name__)


def _strip_additional_properties(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            k: _strip_additional_properties(v)
            for k, v in schema.items()
            if k != "additionalProperties"
        }
    if isinstance(schema, list):
        return [_strip_additional_properties(item) for item in schema]
    return schema


def _map_genai_error(exc: genai_errors.APIError) -> Exception:
    code = getattr(exc, "code", None)
    if code in (401, 402, 403):
        return LLMAuthError(str(exc))
    if code == 429:
        return LLMRateLimitError(str(exc))
    if code in (500, 502, 503, 504):
        return LLMUnavailableError(str(exc))
    return LLMRequestError(str(exc))


class GeminiProvider:
    """LLMProvider implementation backed by google-genai."""

    name: str = "gemini"

    def __init__(
        self,
        *,
        model: str,
        api_key_env: str = "GEMINI_API_KEY",
        timeout_seconds: int = 60,
        thinking_level: str | None = None,
        thinking_budget: int | None = None,
        client: Any | None = None,
    ) -> None:
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._thinking_level = thinking_level
        self._thinking_budget = thinking_budget
        if client is not None:
            self._client = client
        else:
            api_key = os.environ.get(api_key_env, "")
            if not api_key:
                raise LLMAuthError(f"Missing API key in environment variable '{api_key_env}'")
            self._client = genai.Client(
                api_key=api_key,
                http_options=genai_types.HttpOptions(
                    timeout=timeout_seconds * 1000,
                    retry_options=genai_types.HttpRetryOptions(attempts=1),
                ),
            )

    def generate(self, req: LLMRequest[T]) -> LLMResponse[T]:
        """Generate a structured response validated against req.output_schema."""
        schema_dict = _strip_additional_properties(req.output_schema.model_json_schema())
        thinking_cfg: genai_types.ThinkingConfig | None = None
        if self._thinking_level is not None or self._thinking_budget is not None:
            thinking_kwargs: dict[str, Any] = {}
            if self._thinking_level is not None:
                thinking_kwargs["thinking_level"] = self._thinking_level.upper()
            if self._thinking_budget is not None:
                thinking_kwargs["thinking_budget"] = self._thinking_budget
            thinking_cfg = genai_types.ThinkingConfig(**thinking_kwargs)

        config = genai_types.GenerateContentConfig(
            system_instruction=req.system,
            temperature=req.temperature,
            max_output_tokens=req.max_output_tokens,
            response_mime_type="application/json",
            response_schema=schema_dict,
            thinking_config=thinking_cfg,
        )
        logger.info(
            "stage=llm_call_start provider=%s model=%s task=%s schema=%s "
            "prompt_chars=%d timeout_s=%d thinking=%s",
            self.name,
            self._model,
            req.task,
            req.output_schema.__name__,
            len(req.user),
            self._timeout_seconds,
            self._thinking_level or self._thinking_budget or "default",
        )
        logger.debug(
            "stage=llm_call_payload model=%s task=%s system=%r user_preview=%r",
            self._model,
            req.task,
            req.system,
            req.user[:500],
        )
        t0 = time.monotonic()
        try:
            resp = self._client.models.generate_content(
                model=self._model,
                contents=req.user,
                config=config,
            )
        except genai_errors.APIError as exc:
            ms = int((time.monotonic() - t0) * 1000)
            logger.warning(
                "stage=llm_call_error provider=%s model=%s task=%s elapsed_ms=%d error=%s",
                self.name,
                self._model,
                req.task,
                ms,
                exc,
            )
            raise _map_genai_error(exc) from exc
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            logger.warning(
                "stage=llm_call_error provider=%s model=%s task=%s elapsed_ms=%d error=%r",
                self.name,
                self._model,
                req.task,
                ms,
                exc,
            )
            raise LLMUnavailableError(f"Transport error calling {self._model}: {exc}") from exc

        ms = int((time.monotonic() - t0) * 1000)
        raw_text = getattr(resp, "text", None) or ""
        usage = getattr(resp, "usage_metadata", None)
        input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        logger.info(
            "stage=llm_call_done provider=%s model=%s task=%s elapsed_ms=%d "
            "input_tokens=%d output_tokens=%d response_chars=%d",
            self.name,
            self._model,
            req.task,
            ms,
            input_tokens,
            output_tokens,
            len(raw_text),
        )
        logger.debug(
            "stage=llm_call_response model=%s task=%s raw_text=%r",
            self._model,
            req.task,
            raw_text[:1000],
        )
        try:
            parsed = req.output_schema.model_validate_json(raw_text)
        except (ValidationError, ValueError) as exc:
            raise LLMOutputError(f"Invalid structured output from {self._model}: {exc}") from exc

        return LLMResponse(
            output=parsed,
            provider=self.name,
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
