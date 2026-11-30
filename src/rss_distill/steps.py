"""Generic pipeline step registry shared by CLI stage commands and Web /processing."""

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from rss_distill.container import AppContainer
from rss_distill.domain import RunTrigger, StageStat, StageStatus
from rss_distill.pipeline import (
    compress_articles_stage,
    extract_stage,
    fetch_stage,
    rank_stage,
)


@dataclass(frozen=True)
class StepResult:
    """Result returned by executing a single registered pipeline step."""

    stat: StageStat
    message: str
    payload: Any
    exit_code: int = 0


class PipelineStep(Protocol):
    """Contract for a single inspectable and runnable pipeline step."""

    name: str
    step_number: int
    title: str
    description: str
    requires_time_range: bool

    def inspect(self, container: AppContainer) -> StageStat: ...

    def run(
        self,
        container: AppContainer,
        *,
        trigger: RunTrigger = "manual",
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> StepResult: ...


class FetchStep:
    """Step 1: Fetch RSS/Atom feeds and persist new articles."""

    name = "fetch"
    step_number = 1
    title = "Fetch RSS Feeds"
    description = "Fetch configured feeds with ETag/Last-Modified and save new articles."
    requires_time_range = False

    def inspect(self, container: AppContainer) -> StageStat:
        feeds = container.repository.list_feeds()
        failing = sum(1 for f in feeds if f.consecutive_failures > 0)
        pending = container.repository.list_pending_articles(limit=200)
        status: StageStatus = "warning" if failing else ("done" if feeds else "idle")
        return StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status=status,
            badge_text="Partial" if failing else ("Ready" if feeds else "Idle"),
            headline=f"{len(feeds) - failing}/{len(feeds)} feeds OK · {len(pending)} pending",
            metrics=[
                ("Feeds", str(len(feeds))),
                ("Failing", str(failing)),
                ("Pending Queue", str(len(pending))),
            ],
            expanded=True,
        )

    def run(
        self,
        container: AppContainer,
        *,
        trigger: RunTrigger = "manual",
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> StepResult:
        _ = (trigger, from_ts, to_ts)
        t0 = time.monotonic()
        ok, failed, new_cnt = fetch_stage(
            config=container.config,
            clock=container.clock,
            http=container.http,
            feed_parser=container.feed_parser,
            repo=container.repository,
        )
        elapsed = f"{time.monotonic() - t0:.1f}s"
        status: StageStatus = "error" if (failed and ok == 0) else ("warning" if failed else "done")
        stat = StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status=status,
            badge_text=status.upper(),
            headline=f"{ok}/{ok + failed} feeds OK · +{new_cnt} new ({elapsed})",
            metrics=[
                ("Feeds OK", str(ok)),
                ("Feeds Failed", str(failed)),
                ("New Articles", str(new_cnt)),
                ("Duration", elapsed),
            ],
            expanded=True,
        )
        pending = container.repository.list_pending_articles(limit=200)
        payload = {
            "feeds_ok": ok,
            "feeds_failed": failed,
            "new_articles": new_cnt,
            "pending": [a.model_dump(mode="json") for a in pending],
        }
        exit_code = 1 if (failed > 0 and ok == 0 and container.config.feeds) else 0
        msg = f"Fetch complete: {ok} OK, {failed} failed, {new_cnt} new ({elapsed})"
        return StepResult(stat=stat, message=msg, payload=payload, exit_code=exit_code)


class ExtractStep:
    """Step 2: Extract full article text for pending articles."""

    name = "extract"
    step_number = 2
    title = "Extract Full Articles"
    description = "Run configured extraction strategies on unextracted articles in time range."
    requires_time_range = True

    def inspect(self, container: AppContainer) -> StageStat:
        pending = container.repository.list_pending_articles(limit=200)
        extracted_cnt = sum(1 for a in pending if a.extracted_text is not None)
        unextracted_cnt = len(pending) - extracted_cnt
        status: StageStatus = (
            "done"
            if (pending and unextracted_cnt == 0)
            else ("pending" if unextracted_cnt > 0 else "idle")
        )
        badge = (
            "Ready"
            if (pending and unextracted_cnt == 0)
            else ("Pending" if unextracted_cnt > 0 else "Idle")
        )
        return StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status=status,
            badge_text=badge,
            headline=f"{extracted_cnt}/{len(pending)} extracted · {unextracted_cnt} waiting",
            metrics=[
                ("Extracted", str(extracted_cnt)),
                ("Waiting", str(unextracted_cnt)),
            ],
            expanded=unextracted_cnt > 0,
            requires_time_range=self.requires_time_range,
        )

    def run(
        self,
        container: AppContainer,
        *,
        trigger: RunTrigger = "manual",
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> StepResult:
        _ = trigger
        t0 = time.monotonic()
        extracted = extract_stage(
            config=container.config,
            http=container.http,
            extractor=container.extractor,
            repo=container.repository,
            from_ts=from_ts,
            to_ts=to_ts,
            image_processor=container.image_processor,
        )
        elapsed = f"{time.monotonic() - t0:.1f}s"
        avg_chars = (
            int(sum(len(a.extracted_text or "") for a in extracted) / len(extracted))
            if extracted
            else 0
        )
        stat = StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status="done",
            badge_text="DONE",
            headline=f"{len(extracted)} ready · avg {avg_chars} chars ({elapsed})",
            metrics=[
                ("Extracted Ready", str(len(extracted))),
                ("Avg Chars", str(avg_chars)),
                ("Duration", elapsed),
            ],
            expanded=True,
            requires_time_range=self.requires_time_range,
        )
        payload = [a.model_dump(mode="json") for a in extracted]
        return StepResult(
            stat=stat,
            message=f"Extract complete: {len(extracted)} articles ready ({elapsed})",
            payload=payload,
        )


class DedupeStep:
    """Step (deferred): Deduplicate candidates against each other and recent delivered articles."""

    name = "dedupe"
    step_number = 4
    title = "Deduplicate"
    description = "Group same-event candidates and filter repeats from the recent window."
    requires_time_range = True

    def inspect(self, container: AppContainer) -> StageStat:
        pending = container.repository.list_pending_articles(limit=200)
        issues = container.repository.list_issues()
        win_h = container.config.dedupe.recent_window_hours
        status: StageStatus = "pending" if pending else ("done" if issues else "idle")
        badge = "Pending" if pending else ("Done" if issues else "Idle")
        headline = (
            f"{len(pending)} candidates · {win_h}h window"
            if pending
            else ("All candidates deduplicated" if issues else f"0 candidates · {win_h}h window")
        )
        return StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status=status,
            badge_text=badge,
            headline=headline,
            metrics=[
                ("Candidates", str(len(pending))),
                ("Threshold", f"{container.config.dedupe.title_similarity_threshold:.2f}"),
            ],
            expanded=False,
        )

    def run(
        self,
        container: AppContainer,
        *,
        trigger: RunTrigger = "manual",
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> StepResult:
        _ = (trigger, from_ts, to_ts)
        t0 = time.monotonic()
        max_total = (
            container.config.reader.max_articles_per_batch
            * container.config.reader.max_batches_per_run
        )
        pending = container.repository.list_pending_articles(limit=max_total)
        since = container.clock.now() - timedelta(hours=container.config.dedupe.recent_window_hours)
        recent = container.repository.list_recent_delivered_articles(since)
        res = container.deduplicator.dedupe(pending, recent)
        elapsed = f"{time.monotonic() - t0:.1f}s"
        stat = StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status="done",
            badge_text="DONE",
            headline=f"{len(res.groups)} groups · {len(res.repeat_ids)} repeats ({elapsed})",
            metrics=[
                ("Candidates", str(len(pending))),
                ("Groups", str(len(res.groups))),
                ("Repeats", str(len(res.repeat_ids))),
                ("Duration", elapsed),
            ],
            expanded=True,
        )
        return StepResult(
            stat=stat,
            message=f"Dedupe complete: {len(res.groups)} groups, {len(res.repeat_ids)} repeats",
            payload=res.model_dump(mode="json"),
        )


class RankStep:
    """Step (deferred): Rank and filter pending articles using 4-tier regex rules."""

    name = "rank"
    step_number = 5
    title = "Rank & Filter (4-Tier Regex)"
    description = "Score and group articles per category using always/more/less/never rules."
    requires_time_range = True

    def inspect(self, container: AppContainer) -> StageStat:
        pending = container.repository.list_pending_articles(limit=200)
        issues = container.repository.list_issues()
        status: StageStatus = "pending" if pending else ("done" if issues else "idle")
        badge = "Pending" if pending else ("Done" if issues else "Idle")
        headline = (
            f"{len(pending)} candidates · 4-tier regex"
            if pending
            else ("All candidates ranked" if issues else "0 candidates · 4-tier regex")
        )
        return StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status=status,
            badge_text=badge,
            headline=headline,
            metrics=[
                ("Always rules", str(len(container.config.filters.always_regex))),
                ("More rules", str(len(container.config.filters.effective_more_regex()))),
                ("Less rules", str(len(container.config.filters.less_regex))),
                ("Never rules", str(len(container.config.filters.effective_never_regex()))),
            ],
            expanded=False,
        )

    def run(
        self,
        container: AppContainer,
        *,
        trigger: RunTrigger = "manual",
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> StepResult:
        _ = (trigger, from_ts, to_ts)
        t0 = time.monotonic()
        briefing, _survivors, _recent = rank_stage(
            config=container.config,
            clock=container.clock,
            deduplicator=container.deduplicator,
            repo=container.repository,
            ranker=container.ranker,
        )
        elapsed = f"{time.monotonic() - t0:.1f}s"
        leads = sum(
            1 for topics in briefing.by_category.values() for t in topics if t.tier == "lead"
        )
        total_topics = sum(len(t) for t in briefing.by_category.values())
        stat = StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status="done",
            badge_text="DONE",
            headline=f"{len(briefing.by_category)} categories · {leads} leads ({elapsed})",
            metrics=[
                ("Categories", str(len(briefing.by_category))),
                ("Topics", str(total_topics)),
                ("Lead Topics", str(leads)),
                ("Blocked (Never)", str(len(briefing.blocked_article_ids))),
            ],
            expanded=True,
        )
        msg = f"Rank complete: {total_topics} topics across {len(briefing.by_category)} categories"
        return StepResult(stat=stat, message=msg, payload=briefing.model_dump(mode="json"))


class CompressStep:
    """Step 3: Compress each extracted article using per-feed prompt/model/provider."""

    name = "compress"
    step_number = 3
    title = "Compress Articles"
    description = "Compress each uncompressed article in the selected time range."
    requires_time_range = True

    def inspect(self, container: AppContainer) -> StageStat:
        recent = container.repository.list_articles_in_range(include_ignored=False, limit=200)
        compressed_cnt = sum(1 for a in recent if a.compressed_text is not None)
        waiting_cnt = len(recent) - compressed_cnt
        status: StageStatus = (
            "done" if (recent and waiting_cnt == 0) else ("pending" if waiting_cnt > 0 else "idle")
        )
        badge = (
            "Done" if (recent and waiting_cnt == 0) else ("Pending" if waiting_cnt > 0 else "Idle")
        )
        return StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status=status,
            badge_text=badge,
            headline=f"{compressed_cnt}/{len(recent)} compressed · {waiting_cnt} waiting",
            metrics=[
                ("Compressed", str(compressed_cnt)),
                ("Waiting", str(waiting_cnt)),
                ("LLM Enabled", "Yes" if container.config.llm.enabled else "Passthrough"),
            ],
            expanded=True,
            requires_time_range=self.requires_time_range,
        )

    def run(
        self,
        container: AppContainer,
        *,
        trigger: RunTrigger = "manual",
        from_ts: datetime | None = None,
        to_ts: datetime | None = None,
    ) -> StepResult:
        t0 = time.monotonic()
        run = container.repository.create_run(trigger, container.clock.now())
        compressed, tokens = compress_articles_stage(
            config=container.config,
            clock=container.clock,
            repo=container.repository,
            provider_resolver=container.compress_provider_resolver,
            from_ts=from_ts,
            to_ts=to_ts,
            run_id=run.id,
        )
        container.repository.finish_run(
            run.id,
            finished_at=container.clock.now(),
            status="ok",
            feeds_ok=0,
            feeds_failed=0,
            new_articles=0,
            llm_input_tokens=tokens,
            error=None,
        )
        elapsed = f"{time.monotonic() - t0:.1f}s"
        stat = StageStat(
            stage=self.name,
            step_number=self.step_number,
            title=self.title,
            status="done" if compressed else "idle",
            badge_text="DONE" if compressed else "NO NEW",
            headline=(
                f"{len(compressed)} articles compressed · {elapsed}"
                if compressed
                else f"No uncompressed articles ({elapsed})"
            ),
            metrics=[
                ("Compressed", str(len(compressed))),
                ("Input Tokens", str(tokens)),
                ("Duration", elapsed),
            ],
            expanded=True,
            requires_time_range=self.requires_time_range,
        )
        payload = [a.model_dump(mode="json") for a in compressed]
        msg = (
            f"Compress complete: {len(compressed)} articles compressed ({elapsed})"
            if compressed
            else "Compress complete: no uncompressed articles"
        )
        return StepResult(stat=stat, message=msg, payload=payload)


PIPELINE_STEPS: tuple[PipelineStep, ...] = (
    FetchStep(),
    ExtractStep(),
    CompressStep(),
)
_STEPS_BY_NAME: dict[str, PipelineStep] = {
    step.name: step for step in (*PIPELINE_STEPS, DedupeStep(), RankStep())
}


def get_step(name: str) -> PipelineStep | None:
    """Return a registered PipelineStep by name, or None."""
    return _STEPS_BY_NAME.get(name)


def inspect_all_steps(
    container: AppContainer,
    overrides: dict[str, StageStat] | None = None,
) -> list[StageStat]:
    """Inspect all registered pipeline steps in order, applying any cached overrides."""
    ovr = overrides or {}
    return [ovr.get(step.name, step.inspect(container)) for step in PIPELINE_STEPS]
