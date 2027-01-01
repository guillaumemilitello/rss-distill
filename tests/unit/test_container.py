"""Unit tests for the composition root container."""

import pytest

from rss_distill.config import AppConfig
from rss_distill.container import _build_distiller, build_app, load_symbol
from rss_distill.core.distillation import PassthroughDistiller
from tests.fakes import (
    FakeDistiller,
    FakeExtractor,
    FakeFeedParser,
    FakeHttpClient,
    FakeRenderer,
    FakeRepository,
    FixedClock,
    ManualScheduler,
    NoopDeduplicator,
)


def test_build_app_with_all_fake_overrides() -> None:
    cfg = AppConfig()
    container = build_app(
        cfg,
        overrides={
            "clock": FixedClock(),
            "http": FakeHttpClient(),
            "feed_parser": FakeFeedParser(),
            "extractor": FakeExtractor(),
            "deduplicator": NoopDeduplicator(),
            "distiller": FakeDistiller(),
            "repository": FakeRepository(),
            "renderer": FakeRenderer(),
            "scheduler": ManualScheduler(),
        },
    )
    assert container.config is cfg


def test_load_symbol_missing_optional_dependency() -> None:
    with pytest.raises(RuntimeError, match="uv sync --extra openai"):
        load_symbol("nonexistent_pkg.mod:Class", extra_hint="openai")


def test_load_symbol_invalid_path() -> None:
    with pytest.raises(ValueError, match="expected 'module:attribute'"):
        load_symbol("no_colon_here")


def test_build_distiller_falls_back_to_passthrough_when_disabled_or_missing_key() -> None:
    assert isinstance(_build_distiller(AppConfig(llm={"enabled": False})), PassthroughDistiller)
    cfg = AppConfig(
        llm={
            "enabled": True,
            "orchestration": "single_pass",
            "models": {
                "fast": {
                    "provider": "gemini",
                    "model": "gemini-3.8-flash",
                    "api_key_env": "MISSING_TEST_KEY_XYZ",
                }
            },
            "routing": {"distill": ["fast"]},
        }
    )
    assert isinstance(_build_distiller(cfg), PassthroughDistiller)
