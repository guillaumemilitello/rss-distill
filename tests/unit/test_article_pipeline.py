"""Unit tests for the 3-step pipeline: fetch -> extract (time range) -> per-article distill."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rss_distill.config import AppConfig, FeedConfig, LLMConfig, ModelProfileConfig, RoutingConfig
from rss_distill.container import build_app
from rss_distill.core.canonical import article_uuid
from rss_distill.core.dedupe import ShingleDeduplicator
from rss_distill.core.distillation import PassthroughDistiller, distill_single_article
from rss_distill.domain import ArticleDistillationOutput, NewArticle
from rss_distill.pipeline import distill_articles_stage, distill_stage, extract_stage
from rss_distill.ports import LLMOutputError, LLMProvider
from tests.fakes import FakeExtractor, FakeLLMProvider, FakeRepository, FixedClock


def test_article_uuid_is_deterministic_from_canonical_url() -> None:
    u1 = article_uuid("https://example.com/post-1")
    u2 = article_uuid("https://example.com/post-1")
    u3 = article_uuid("https://example.com/post-2")
    assert u1 == u2
    assert u1 != u3


@pytest.mark.enable_socket  # TestClient creates an internal socketpair on Windows
def test_extract_and_distill_respect_time_range_and_per_feed_overrides(tmp_path: Path) -> None:
    _ = tmp_path
    t0 = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=2)
    clock = FixedClock(t1)
    repo = FakeRepository()
    feed = repo.upsert_feed("https://example.com/rss", "CustomFeed", "Tech")
    [old_art, new_art] = repo.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g1",
                canonical_url="https://example.com/1",
                url_hash="h1",
                title="Old Article",
                summary="Old summary",
                published_at=t0,
                discovered_at=t1,
            ),
            NewArticle(
                feed_id=feed.id,
                guid="g2",
                canonical_url="https://example.com/2",
                url_hash="h2",
                title="New Article",
                summary="New summary",
                published_at=t1,
                discovered_at=t1,
            ),
        ]
    )

    cfg = AppConfig(
        llm=LLMConfig(
            enabled=True,
            orchestration="single_pass",
            models={"fast": ModelProfileConfig(provider="fake", model="fake-fast")},
            routing=RoutingConfig(distill=["fast"]),
        ),
        feeds=[
            FeedConfig(
                name="CustomFeed",
                url="https://example.com/rss",
                category="Tech",
                distill_provider="fake",
                distill_model="custom-model",
                distill_prompt="Custom feed system prompt",
            )
        ],
    )

    # Extract only articles from t1..t1 -> only new_art is extracted, timestamps unchanged
    extracted = extract_stage(
        config=cfg,
        http=None,  # type: ignore[arg-type]
        extractor=FakeExtractor(),
        repo=repo,
        from_ts=t1,
        to_ts=t1,
    )
    assert [a.id for a in extracted] == [new_art.id]
    old_after = repo.get_article(old_art.id)
    assert old_after is not None
    assert old_after.extracted_text is None
    assert old_after.published_at == t0

    fake_llm = FakeLLMProvider(
        [
            ArticleDistillationOutput(
                tldr="Distilled custom output",
                body="1. **Point 1** — first detail\n2. **Point 2** — second detail",
            )
        ],
        model="custom-model",
    )
    seen_args: list[tuple[str | None, str | None]] = []

    def _resolver(prov: str | None, mod: str | None) -> LLMProvider | None:
        seen_args.append((prov, mod))
        return fake_llm

    distilled, tokens = distill_articles_stage(
        config=cfg,
        clock=clock,
        repo=repo,
        provider_resolver=_resolver,
        from_ts=t1,
        to_ts=t1,
    )
    assert [a.id for a in distilled] == [new_art.id]
    assert tokens == 10
    assert seen_args == [("fake", "custom-model")]
    assert fake_llm.calls[0].system == "Custom feed system prompt"
    saved = repo.get_article(new_art.id)
    assert saved is not None
    assert "Distilled custom output" in (saved.distilled_text or "")
    assert "Point 1" in (saved.distilled_text or "")
    assert saved.distill_input_tokens == 10
    assert saved.distill_output_tokens == 10

    from fastapi.testclient import TestClient

    from rss_distill.config import PricingConfig
    from rss_distill.web import create_app
    from tests.fakes import ManualScheduler

    priced_cfg = cfg.model_copy(
        update={
            "llm": cfg.llm.model_copy(
                update={
                    "pricing_per_million": {"custom-model": PricingConfig(input=0.75, output=3.75)}
                }
            )
        }
    )
    app_container = build_app(
        priced_cfg,
        overrides={"repository": repo, "clock": clock, "scheduler": ManualScheduler()},
    )
    client = TestClient(
        create_app(
            app_container,
            close_repo_on_shutdown=False,
            enable_scheduler=False,
            require_auth=False,
        )
    )
    resp = client.get(f"/api/articles/{new_art.id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["distill_input_tokens"] == 10
    assert data["distill_output_tokens"] == 10
    assert abs(data["distill_cost_usd"] - (10 * 0.75 + 10 * 3.75) / 1_000_000) < 1e-12
    assert saved.distill_model == "custom-model"


def test_container_distill_provider_resolver_and_passthrough_fallback(tmp_path: Path) -> None:
    cfg = AppConfig(
        server={"db_path": str(tmp_path / "c.db")},
        llm=LLMConfig(
            enabled=True,
            orchestration="single_pass",
            models={"fast": ModelProfileConfig(provider="fake", model="fake-fast")},
            routing=RoutingConfig(distill=["fast"]),
        ),
    )
    container = build_app(cfg, overrides={"clock": FixedClock()})
    assert container.distill_provider_resolver is not None
    default_p = container.distill_provider_resolver(None, None)
    assert default_p is not None
    custom_p = container.distill_provider_resolver("fake", "fake-custom")
    assert custom_p is not None
    # Cached hit
    assert container.distill_provider_resolver("fake", "fake-custom") is custom_p
    # Provider without model falls back to configured model for that provider
    inferred_p = container.distill_provider_resolver("fake", None)
    assert inferred_p is not None
    container.repository.close()

    # Disabled LLM returns None from resolver
    disabled_cfg = cfg.model_copy(update={"llm": cfg.llm.model_copy(update={"enabled": False})})
    disabled_c = build_app(disabled_cfg, overrides={"clock": FixedClock()})
    assert disabled_c.distill_provider_resolver is not None
    assert disabled_c.distill_provider_resolver(None, None) is None
    disabled_c.repository.close()


def test_distill_single_article_fallback_and_legacy_distill_stage() -> None:
    clock = FixedClock()
    repo = FakeRepository()
    feed = repo.upsert_feed("https://example.com/rss", "Ex", "Tech")
    [art] = repo.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g-fb",
                canonical_url="https://example.com/fb",
                url_hash="h-fb",
                title="Fallback Title",
                summary="Fallback summary",
                published_at=clock.now(),
                discovered_at=clock.now(),
            )
        ]
    )
    failing_llm = FakeLLMProvider([LLMOutputError("bad json")])
    text, prov, mod, in_tok, out_tok = distill_single_article(art, provider=failing_llm)
    assert text == "Fallback summary"
    assert prov == "passthrough"
    assert mod == "passthrough"
    assert in_tok == 0 and out_tok == 0

    run = repo.create_run("cli", clock.now())
    issue, _tokens = distill_stage(
        config=AppConfig(),
        clock=clock,
        deduplicator=ShingleDeduplicator(),
        distiller=PassthroughDistiller(),
        repo=repo,
        run_id=run.id,
    )
    assert issue is not None
    assert issue.story_count == 1
