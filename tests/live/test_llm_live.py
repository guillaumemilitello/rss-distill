"""Opt-in live LLM tests against configured model profiles."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from rss_distill.adapters.llm_gemini import GeminiProvider
from rss_distill.config import ModelProfileConfig, load_config
from rss_distill.core.distillation_validation import (
    DISTILL_SYSTEM,
    TRIAGE_SYSTEM,
    format_distill_user,
    format_triage_user,
    validate_distillation_output,
    validate_triage_output,
)
from rss_distill.domain import (
    Article,
    DistillationContext,
    DistillationOutput,
    LLMRequest,
    TriageOutput,
)

_FIXTURES_PATH = Path(__file__).parent / "fixtures" / "golden_articles.json"


def _load_profile_params() -> list[tuple[str, ModelProfileConfig]]:
    cfg_path = Path("config/config.yaml")
    if not cfg_path.exists():
        cfg_path = Path("config/config.example.yaml")
    cfg = load_config(cfg_path)
    return [(name, profile) for name, profile in cfg.llm.models.items()]


def _load_golden_articles() -> list[Article]:
    raw = json.loads(_FIXTURES_PATH.read_text(encoding="utf-8"))
    now = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    return [
        Article(
            id=int(item["id"]),
            feed_id=1,
            guid=f"live-{item['id']}",
            canonical_url=f"https://example.com/live/{item['id']}",
            url_hash=f"live-hash-{item['id']}",
            title=str(item["title"]),
            summary=str(item["summary"]),
            extracted_text=str(item["text"]),
            published_at=now,
            discovered_at=now,
        )
        for item in raw
    ]


@pytest.mark.live
@pytest.mark.enable_socket
@pytest.mark.parametrize(("profile_name", "profile"), _load_profile_params())
def test_live_triage_and_distill_golden_set(
    profile_name: str,
    profile: ModelProfileConfig,
) -> None:
    if profile.provider != "gemini":
        pytest.skip(f"Live test only supports gemini provider (got {profile.provider})")
    if not os.environ.get(profile.api_key_env):
        pytest.skip(f"Missing {profile.api_key_env} for profile '{profile_name}'")

    provider = GeminiProvider(
        model=profile.model,
        api_key_env=profile.api_key_env,
        timeout_seconds=profile.timeout_seconds,
        thinking_level=profile.thinking_level,
        thinking_budget=profile.thinking_budget,
    )
    articles = _load_golden_articles()
    ctx = DistillationContext(
        output_language="en",
        category="Tech",
        recent_headlines=["Major cloud provider reports 2-hour DNS outage in US-East"],
        dedupe_groups=[[1, 2]],
    )

    triage_req: LLMRequest[TriageOutput] = LLMRequest(
        task="triage",
        system=TRIAGE_SYSTEM,
        user=format_triage_user(articles, ctx),
        output_schema=TriageOutput,
        temperature=profile.temperature,
        max_output_tokens=profile.max_output_tokens,
    )
    triage_resp = provider.generate(triage_req)
    clusters, repeat_ids = validate_triage_output(
        triage_resp.output, articles, default_category="Tech"
    )
    assert clusters
    covered_in_triage = {aid for c in clusters for aid in c.covered_article_ids} | set(repeat_ids)
    assert covered_in_triage == {a.id for a in articles}

    distill_req: LLMRequest[DistillationOutput] = LLMRequest(
        task="distill",
        system=DISTILL_SYSTEM,
        user=format_distill_user(articles[:5], ctx),
        output_schema=DistillationOutput,
        temperature=profile.temperature,
        max_output_tokens=profile.max_output_tokens,
    )
    distill_resp = provider.generate(distill_req)
    stories, uncovered, _repeats = validate_distillation_output(
        distill_resp.output, articles[:5], forced_category="Tech"
    )
    assert stories
    assert not uncovered
    for story in stories:
        assert story.headline.strip()
        assert story.tldr.strip()
