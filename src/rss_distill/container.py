"""Composition root and lazy-import registries."""

import importlib
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from rss_distill.adapters.auth_argon2 import Argon2PasswordHasher
from rss_distill.adapters.auth_webauthn import PyWebAuthnVerifier
from rss_distill.adapters.clock import SystemClock
from rss_distill.adapters.crypto_aesgcm import MASTER_KEY_ENV, AesGcmSecretCipher
from rss_distill.adapters.extract import TieredExtractor
from rss_distill.adapters.feed_feedparser import FeedparserParser
from rss_distill.adapters.http_httpx import HttpxClient
from rss_distill.adapters.images_pillow import PillowImageProcessor
from rss_distill.adapters.llm_decorators import (
    BudgetGuardProvider,
    ConfigModelRouter,
    DailyTokenTracker,
    FallbackChainProvider,
    RepositoryTokenTracker,
    RetryingProvider,
    TokenTracker,
)
from rss_distill.adapters.render_jinja import JinjaRenderer
from rss_distill.adapters.repo_sqlite import SqliteRepository
from rss_distill.adapters.scheduler import AsyncIntervalScheduler
from rss_distill.config import AppConfig, ModelProfileConfig, min_active_refresh_interval
from rss_distill.core.compression import (
    MultiStageCompressor,
    PassthroughCompressor,
    SinglePassCompressor,
)
from rss_distill.domain import LLMTask
from rss_distill.ports import (
    Clock,
    Compressor,
    ContentExtractor,
    Deduplicator,
    FeedParser,
    HttpClient,
    ImageProcessor,
    LLMProvider,
    PasskeyVerifier,
    PasswordHasher,
    Renderer,
    Repository,
    Scheduler,
    SecretCipher,
)

logger = logging.getLogger(__name__)

LLM_PROVIDERS: dict[str, str] = {
    "gemini": "rss_distill.adapters.llm_gemini:GeminiProvider",
    "fake": "rss_distill.adapters.llm_fake:FakeLLMProvider",
}

EXTRACTION_STRATEGIES: dict[str, str] = {
    "rss_content": "rss_distill.adapters.extract:RssContentStrategy",
    "trafilatura": "rss_distill.adapters.extract:TrafilaturaStrategy",
    "bs4": "rss_distill.adapters.extract:Bs4Strategy",
    "rss_summary": "rss_distill.adapters.extract:RssSummaryStrategy",
}

DEDUPE_STRATEGIES: dict[str, str] = {
    "shingle": "rss_distill.core.dedupe:ShingleDeduplicator",
}


def load_symbol(import_path: str, *, extra_hint: str | None = None) -> Any:
    """Lazily import a 'module:attribute' symbol with a clear missing-dependency error."""
    module_path, _, attr_name = import_path.partition(":")
    if not module_path or not attr_name:
        raise ValueError(f"Invalid import path '{import_path}'; expected 'module:attribute'")
    try:
        module = importlib.import_module(module_path)
    except ModuleNotFoundError as exc:
        if extra_hint:
            raise RuntimeError(
                f"Optional dependency missing for '{import_path}': {exc.name}. "
                f"Install with: uv sync --extra {extra_hint}"
            ) from exc
        raise RuntimeError(f"Failed to import '{import_path}': {exc}") from exc
    if not hasattr(module, attr_name):
        raise AttributeError(f"Module '{module_path}' has no attribute '{attr_name}'")
    return getattr(module, attr_name)


@dataclass(frozen=True)
class AppContainer:
    """Wired application dependencies."""

    config: AppConfig
    clock: Clock
    http: HttpClient
    feed_parser: FeedParser
    extractor: ContentExtractor
    deduplicator: Deduplicator
    compressor: Compressor
    repository: Repository
    renderer: Renderer
    scheduler: Scheduler
    image_processor: ImageProcessor | None = None
    compress_provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None
    password_hasher: PasswordHasher | None = None
    secret_cipher: SecretCipher | None = None
    passkey_verifier: PasskeyVerifier | None = None


def _build_extractor(config: AppConfig) -> ContentExtractor:
    strategies = [
        load_symbol(EXTRACTION_STRATEGIES[name])() for name in config.extraction.strategies
    ]
    return TieredExtractor(
        strategies,
        min_words=config.reader.min_words,
        max_chars=config.reader.max_chars_per_article,
    )


def _build_provider(
    profile: ModelProfileConfig,
    tracker: TokenTracker,
    daily_budget: int,
) -> LLMProvider | None:
    if profile.provider == "gemini" and not os.environ.get(profile.api_key_env):
        return None
    cls = load_symbol(LLM_PROVIDERS[profile.provider], extra_hint=profile.provider)
    kwargs: dict[str, Any] = {
        "model": profile.model,
        "api_key_env": profile.api_key_env,
        "timeout_seconds": profile.timeout_seconds,
    }
    if profile.provider == "gemini":
        kwargs["thinking_level"] = profile.thinking_level
        kwargs["thinking_budget"] = profile.thinking_budget
    inner: LLMProvider = cls(**kwargs)
    return BudgetGuardProvider(
        inner,
        tracker=tracker,
        max_input_tokens_per_day=daily_budget,
    )


def _build_compressor(config: AppConfig, *, tracker: TokenTracker | None = None) -> Compressor:
    if not config.llm.enabled or config.llm.orchestration == "passthrough":
        return PassthroughCompressor()

    active_tracker: TokenTracker = tracker if tracker is not None else DailyTokenTracker()
    routes: dict[LLMTask, LLMProvider] = {}
    for task_name, profile_names in (
        ("triage", config.llm.routing.triage),
        ("compress", config.llm.routing.compress),
    ):
        task: LLMTask = task_name  # type: ignore[assignment]
        providers = [
            p
            for name in profile_names
            if (
                p := _build_provider(
                    config.llm.models[name],
                    active_tracker,
                    config.llm.daily_input_token_budget,
                )
            )
            is not None
        ]
        if providers:
            routes[task] = RetryingProvider(
                FallbackChainProvider(providers),
                attempts=config.llm.retry_attempts,
            )

    if "compress" not in routes or (
        config.llm.orchestration == "multi_stage" and "triage" not in routes
    ):
        logger.warning("LLM enabled but API keys missing for configured routes; using passthrough")
        return PassthroughCompressor()

    router = ConfigModelRouter(routes)
    if config.llm.orchestration == "multi_stage":
        return MultiStageCompressor(
            router,
            compress_chunk_size=config.llm.compress_chunk_size,
            triage_lead_chars=config.llm.triage_lead_chars,
            max_chars_per_article=config.llm.prompt_max_chars_per_article,
            triage_system_prompt=config.llm.triage_system_prompt,
            compress_system_prompt=config.llm.compress_system_prompt,
        )
    return SinglePassCompressor(
        router,
        chunk_size=config.llm.compress_chunk_size,
        max_chars_per_article=config.llm.prompt_max_chars_per_article,
        system_prompt=config.llm.compress_system_prompt,
    )


def _build_compress_provider_resolver(
    config: AppConfig,
    *,
    tracker: TokenTracker | None = None,
) -> Callable[[str | None, str | None], LLMProvider | None]:
    active_tracker: TokenTracker = tracker if tracker is not None else DailyTokenTracker()
    cache: dict[tuple[str | None, str | None], LLMProvider | None] = {}

    def _default_provider() -> LLMProvider | None:
        if not config.llm.enabled or config.llm.orchestration == "passthrough":
            return None
        providers = [
            p
            for name in config.llm.routing.compress
            if (
                p := _build_provider(
                    config.llm.models[name],
                    active_tracker,
                    config.llm.daily_input_token_budget,
                )
            )
            is not None
        ]
        if not providers:
            return None
        return RetryingProvider(
            FallbackChainProvider(providers),
            attempts=config.llm.retry_attempts,
        )

    def _resolve(provider_name: str | None, model_name: str | None) -> LLMProvider | None:
        if not config.llm.enabled or config.llm.orchestration == "passthrough":
            return None
        key = (provider_name or None, model_name or None)
        if key in cache:
            return cache[key]
        if not key[0] and not key[1]:
            resolved = _default_provider()
            cache[key] = resolved
            return resolved
        prov_name = key[0] or "gemini"
        model_id = key[1]
        if not model_id:
            # Find first matching model in config.llm.models for this provider, else default
            for prof in config.llm.models.values():
                if prof.provider == prov_name:
                    model_id = prof.model
                    break
        if not model_id:
            resolved = _default_provider()
            cache[key] = resolved
            return resolved
        profile = ModelProfileConfig(provider=prov_name, model=model_id)
        built = _build_provider(profile, active_tracker, config.llm.daily_input_token_budget)
        resolved = (
            RetryingProvider(built, attempts=config.llm.retry_attempts)
            if built is not None
            else _default_provider()
        )
        cache[key] = resolved
        return resolved

    return _resolve


def _build_deduplicator(config: AppConfig) -> Deduplicator:
    cls = load_symbol(DEDUPE_STRATEGIES[config.dedupe.strategy])
    return cls(threshold=config.dedupe.title_similarity_threshold)  # type: ignore[no-any-return]


def build_app(config: AppConfig, overrides: Mapping[str, Any] | None = None) -> AppContainer:
    """Build the application dependency graph from config and optional test overrides."""
    ovr = overrides or {}
    clock: Clock = ovr["clock"] if "clock" in ovr else SystemClock()
    http: HttpClient = ovr["http"] if "http" in ovr else HttpxClient()
    feed_parser: FeedParser = ovr["feed_parser"] if "feed_parser" in ovr else FeedparserParser()
    extractor: ContentExtractor = (
        ovr["extractor"] if "extractor" in ovr else _build_extractor(config)
    )
    deduplicator: Deduplicator = (
        ovr["deduplicator"] if "deduplicator" in ovr else _build_deduplicator(config)
    )
    repository: Repository = (
        ovr["repository"] if "repository" in ovr else SqliteRepository(config.server.db_path)
    )
    token_tracker = RepositoryTokenTracker(repository, clock)
    compressor: Compressor = (
        ovr["compressor"]
        if "compressor" in ovr
        else _build_compressor(config, tracker=token_tracker)
    )
    renderer: Renderer = (
        ovr["renderer"] if "renderer" in ovr else JinjaRenderer(title=config.reader.title)
    )
    scheduler: Scheduler = (
        ovr["scheduler"]
        if "scheduler" in ovr
        else AsyncIntervalScheduler(min_active_refresh_interval(config), clock)
    )
    password_hasher: PasswordHasher = (
        ovr["password_hasher"] if "password_hasher" in ovr else Argon2PasswordHasher()
    )
    passkey_verifier: PasskeyVerifier = (
        ovr["passkey_verifier"] if "passkey_verifier" in ovr else PyWebAuthnVerifier()
    )
    secret_cipher: SecretCipher | None
    if "secret_cipher" in ovr:
        secret_cipher = ovr["secret_cipher"]
    elif os.environ.get(MASTER_KEY_ENV, "").strip():
        secret_cipher = AesGcmSecretCipher()
    else:
        secret_cipher = None
    return AppContainer(
        config=config,
        clock=clock,
        http=http,
        feed_parser=feed_parser,
        extractor=extractor,
        deduplicator=deduplicator,
        compressor=compressor,
        repository=repository,
        renderer=renderer,
        scheduler=scheduler,
        image_processor=(
            ovr["image_processor"] if "image_processor" in ovr else PillowImageProcessor()
        ),
        compress_provider_resolver=ovr.get(
            "compress_provider_resolver",
            _build_compress_provider_resolver(config, tracker=token_tracker),
        ),
        password_hasher=password_hasher,
        secret_cipher=secret_cipher,
        passkey_verifier=passkey_verifier,
    )


def rebuild_for_config(container: AppContainer, new_config: AppConfig) -> AppContainer:
    """Rebuild config-dependent services while preserving stateful repository/clock/http."""
    if isinstance(container.scheduler, AsyncIntervalScheduler):
        container.scheduler.update_interval(min_active_refresh_interval(new_config))
    token_tracker = RepositoryTokenTracker(container.repository, container.clock)
    return replace(
        container,
        config=new_config,
        extractor=_build_extractor(new_config),
        deduplicator=_build_deduplicator(new_config),
        compressor=_build_compressor(new_config, tracker=token_tracker),
        renderer=JinjaRenderer(title=new_config.reader.title),
        compress_provider_resolver=_build_compress_provider_resolver(
            new_config, tracker=token_tracker
        ),
    )
