"""Operational CLI helpers: check-feeds, status, prune, and preview."""

import json
from datetime import UTC, timedelta
from pathlib import Path
from typing import Literal

from rss_distill.adapters.feed_feedparser import FeedparserParser
from rss_distill.adapters.llm_decorators import ConfigModelRouter
from rss_distill.adapters.llm_gemini import GeminiProvider
from rss_distill.config import AppConfig
from rss_distill.core.distillation import (
    PROMPT_VERSION,
    PassthroughDistiller,
    SinglePassDistiller,
)
from rss_distill.domain import Article, DistillationContext, Feed, Issue, IssueView, LLMTask
from rss_distill.ports import (
    Clock,
    Distiller,
    FeedParseError,
    FeedParser,
    HttpClient,
    HttpError,
    LLMProvider,
    Renderer,
    Repository,
)


def check_feeds(
    config: AppConfig,
    http: HttpClient,
    feed_parser: FeedParser,
) -> tuple[int, list[str]]:
    """Fetch and parse every configured feed without writing to the database."""
    lines: list[str] = []
    any_failed = False
    for feed in config.feeds:
        try:
            resp = http.get(feed.url)
            if resp.status_code >= 400:
                raise HttpError(f"HTTP {resp.status_code}")
            parsed = feed_parser.parse(resp.body, resp.final_url)
            lines.append(f"[OK] {feed.name} ({feed.category}): {len(parsed.entries)} entries")
        except (HttpError, FeedParseError) as exc:
            lines.append(f"[FAIL] {feed.name} ({feed.url}): {exc}")
            any_failed = True
    return (1 if any_failed else 0), lines


def _file_kb(path_str: str | None) -> str:
    if not path_str or path_str == ":memory:":
        return "0.0 KB"
    path = Path(path_str)
    if not path.exists():
        return "0.0 KB"
    return f"{path.stat().st_size / 1024:.1f} KB"


def format_status_report(config: AppConfig, repo: Repository, clock: Clock) -> str:
    """Format a human-readable status report covering runs, feeds, counts, and cost."""
    runs = repo.list_runs(limit=5)
    feeds = repo.list_feeds()
    counts = repo.count_articles_by_status()
    today_start = clock.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    usage = repo.get_token_usage_since(today_start)

    lines: list[str] = [
        f"Title: {config.reader.title}",
        f"Storage: db={_file_kb(config.server.db_path)} log={_file_kb(config.logging.file_path)}",
        (
            f"Articles: pending={counts.pending} delivered={counts.delivered} "
            f"ignored={counts.ignored}"
        ),
        "",
        "Recent Runs:",
    ]
    if runs:
        for r in runs:
            lines.append(
                f"  #{r.id} [{r.status}] trigger={r.trigger} "
                f"feeds={r.feeds_ok}/{r.feeds_failed} new={r.new_articles} "
                f"tokens={r.llm_input_tokens} started={r.started_at.isoformat()}"
            )
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Feed Health:")
    if feeds:
        for f in feeds:
            err = f" error={f.last_error}" if f.last_error else ""
            lines.append(f"  {f.name} ({f.category}): failures={f.consecutive_failures}{err}")
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append("Tokens & Estimated Cost Today (UTC):")
    if usage:
        total_cost = 0.0
        for item in usage:
            pricing = config.llm.pricing_per_million.get(item.model)
            cost = 0.0
            if pricing is not None:
                cost = (
                    item.input_tokens * pricing.input + item.output_tokens * pricing.output
                ) / 1_000_000.0
            total_cost += cost
            lines.append(
                f"  {item.model}: in={item.input_tokens} out={item.output_tokens} "
                f"est_usd=${cost:.4f}"
            )
        lines.append(f"  Total est_usd=${total_cost:.4f}")
    else:
        lines.append("  0 tokens today")
    return "\n".join(lines)


def prune_old_article_text(
    repo: Repository,
    clock: Clock,
    days: int,
    *,
    keep_runs: int | None = None,
    delete_articles_days: int = 0,
) -> tuple[int, int]:
    """Null out article.text older than `days` and optionally prune old runs/rows."""
    cutoff = clock.now() - timedelta(days=days)
    pruned_articles = repo.prune_article_text(cutoff) if days > 0 else 0
    if delete_articles_days > 0:
        del_cutoff = clock.now() - timedelta(days=delete_articles_days)
        repo.delete_old_articles(del_cutoff)
    pruned_runs = repo.prune_old_runs(keep_runs) if keep_runs is not None else 0
    return pruned_articles, pruned_runs


def _load_fixture_articles(fixtures_dir: Path, clock: Clock) -> list[Article]:
    now = clock.now()
    articles: list[Article] = []
    next_id = 1
    parser = FeedparserParser()

    for file_path in sorted(fixtures_dir.iterdir()):
        if not file_path.is_file():
            continue
        suffix = file_path.suffix.lower()
        if suffix == ".json":
            raw_items = json.loads(file_path.read_text(encoding="utf-8"))
            if isinstance(raw_items, list):
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    articles.append(
                        Article(
                            id=next_id,
                            feed_id=1,
                            guid=f"fixture-{next_id}",
                            canonical_url=str(
                                item.get("url") or f"https://example.com/preview/{next_id}"
                            ),
                            url_hash=f"preview-hash-{next_id}",
                            title=str(item.get("title") or f"Article {next_id}"),
                            summary=str(item.get("summary") or ""),
                            extracted_text=str(item.get("text") or item.get("summary") or ""),
                            published_at=now,
                            discovered_at=now,
                        )
                    )
                    next_id += 1
        elif suffix in {".xml", ".rss", ".atom"}:
            parsed = parser.parse(file_path.read_bytes(), f"https://example.com/{file_path.name}")
            for entry in parsed.entries:
                articles.append(
                    Article(
                        id=next_id,
                        feed_id=1,
                        guid=entry.guid or f"fixture-{next_id}",
                        canonical_url=entry.url or f"https://example.com/preview/{next_id}",
                        url_hash=f"preview-hash-{next_id}",
                        title=entry.title,
                        summary=entry.summary,
                        extracted_text=entry.content or entry.summary or entry.title,
                        published_at=entry.published_at or now,
                        discovered_at=now,
                    )
                )
                next_id += 1
    return articles


def render_preview_from_fixtures(
    fixtures_dir: Path,
    *,
    provider: Literal["fake", "gemini"],
    config: AppConfig,
    renderer: Renderer,
    clock: Clock,
    output_path: Path,
) -> Path:
    """Render an Issue HTML preview from local JSON or RSS/Atom fixture files."""
    articles = _load_fixture_articles(fixtures_dir, clock)
    distiller: Distiller = PassthroughDistiller()
    if provider == "gemini":
        distill_route = config.llm.routing.distill
        profile = config.llm.models.get(distill_route[0]) if distill_route else None
        if profile is not None and profile.provider == "gemini":
            llm_provider: LLMProvider = GeminiProvider(
                model=profile.model,
                api_key_env=profile.api_key_env,
                timeout_seconds=profile.timeout_seconds,
                thinking_level=profile.thinking_level,
                thinking_budget=profile.thinking_budget,
            )
            routes: dict[LLMTask, LLMProvider] = {"distill": llm_provider}
            distiller = SinglePassDistiller(ConfigModelRouter(routes))

    distill_res = distiller.distill(
        articles,
        DistillationContext(output_language=config.reader.output_language, category="Preview"),
    )
    issue = Issue(
        id=1,
        run_id=1,
        created_at=clock.now(),
        story_count=len(distill_res.stories),
        provider=provider,
        model=distill_res.models_used,
        prompt_version=PROMPT_VERSION,
        input_tokens=distill_res.input_tokens,
        output_tokens=distill_res.output_tokens,
    )
    view = IssueView(
        issue=issue,
        stories=distill_res.stories,
        articles_by_id={a.id: a for a in articles},
        feeds_by_id={
            1: Feed(
                id=1, url="https://example.com/preview.xml", name="Fixtures", category="Preview"
            )
        },
    )
    html = renderer.render_issue(view, issues=[issue])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html, encoding="utf-8")
    return output_path
