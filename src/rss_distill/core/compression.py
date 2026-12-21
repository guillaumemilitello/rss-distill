"""Compressor implementations (Passthrough, SinglePass, MultiStage)."""

import json
import logging

from rss_distill.core.compression_validation import (
    ARTICLE_COMPRESS_SYSTEM,
    COMPRESS_SYSTEM,
    PROMPT_VERSION,
    TRIAGE_SYSTEM,
    format_compress_user,
    format_single_article_user,
    format_triage_user,
    validate_compression_output,
    validate_triage_output,
)
from rss_distill.domain import (
    Article,
    ArticleCompressionOutput,
    CompressionContext,
    CompressionOutput,
    CompressionResult,
    LLMRequest,
    Story,
    TriageOutput,
)
from rss_distill.ports import (
    LLMBudgetExceeded,
    LLMError,
    LLMOutputError,
    LLMProvider,
    ModelRouter,
)

__all__ = [
    "PROMPT_VERSION",
    "MultiStageCompressor",
    "PassthroughCompressor",
    "SinglePassCompressor",
    "validate_compression_output",
    "validate_triage_output",
]

logger = logging.getLogger(__name__)


class PassthroughCompressor:
    """Deterministic compressor that builds Story cards without calling an LLM."""

    def compress(self, batch: list[Article], context: CompressionContext) -> CompressionResult:
        """Build one Story card per article from its title and summary."""
        stories = [
            Story(
                headline=article.title,
                category=context.category or "General",
                tldr=(article.summary or article.extracted_text or article.title)[:400],
                key_points=[],
                primary_article_id=article.id,
                covered_article_ids=[article.id],
                kind="new",
            )
            for article in batch
        ]
        return CompressionResult(
            stories=stories,
            uncovered_ids=[],
            repeat_ids=[],
            models_used="passthrough",
            prompt_version=PROMPT_VERSION,
            input_tokens=0,
            output_tokens=0,
        )


class SinglePassCompressor:
    """Single-pass LLM compressor with chunking, bisect, and passthrough fallback."""

    def __init__(
        self,
        router: ModelRouter,
        *,
        min_bisect_size: int = 5,
        chunk_size: int = 0,
        max_chars_per_article: int = 3000,
        system_prompt: str | None = None,
    ) -> None:
        self._router = router
        self._min_bisect_size = min_bisect_size
        self._chunk_size = chunk_size
        self._max_chars_per_article = max_chars_per_article
        self._system_prompt = system_prompt or COMPRESS_SYSTEM
        self._passthrough = PassthroughCompressor()

    def _fallback_on_failure(
        self, batch: list[Article], context: CompressionContext
    ) -> CompressionResult:
        exhausted = [a for a in batch if a.attempts >= 3]
        retryable = [a for a in batch if a.attempts < 3]
        if exhausted:
            pt = self._passthrough.compress(exhausted, context)
            return pt.model_copy(update={"deferred_ids": [a.id for a in retryable]})
        return CompressionResult(
            stories=[],
            uncovered_ids=[],
            repeat_ids=[],
            deferred_ids=[a.id for a in retryable],
            models_used="passthrough",
            prompt_version=PROMPT_VERSION,
            input_tokens=0,
            output_tokens=0,
        )

    def _compress_slice(
        self, batch: list[Article], context: CompressionContext
    ) -> CompressionResult:
        provider = self._router.for_task("compress")
        logger.info(
            "stage=llm_compress articles=%d article_ids=%s",
            len(batch),
            [a.id for a in batch],
        )
        req: LLMRequest[CompressionOutput] = LLMRequest(
            task="compress",
            system=self._system_prompt,
            user=format_compress_user(
                batch, context, max_chars_per_article=self._max_chars_per_article
            ),
            output_schema=CompressionOutput,
        )
        try:
            resp = provider.generate(req)
        except LLMBudgetExceeded as exc:
            logger.warning(
                "stage=llm_compress articles=%d error=%r action=passthrough_budget",
                len(batch),
                str(exc),
            )
            return self._passthrough.compress(batch, context)
        except LLMOutputError as exc:
            logger.warning(
                "stage=llm_compress articles=%d error=%r action=bisect_or_defer",
                len(batch),
                str(exc),
            )
            if len(batch) >= self._min_bisect_size * 2:
                mid = len(batch) // 2
                left = self._compress_slice(batch[:mid], context)
                right = self._compress_slice(batch[mid:], context)
                return CompressionResult(
                    stories=left.stories + right.stories,
                    uncovered_ids=left.uncovered_ids + right.uncovered_ids,
                    repeat_ids=left.repeat_ids + right.repeat_ids,
                    deferred_ids=left.deferred_ids + right.deferred_ids,
                    models_used=left.models_used,
                    prompt_version=PROMPT_VERSION,
                    input_tokens=left.input_tokens + right.input_tokens,
                    output_tokens=left.output_tokens + right.output_tokens,
                )
            return self._fallback_on_failure(batch, context)
        except LLMError as exc:
            logger.warning(
                "stage=llm_compress articles=%d error=%r action=defer_or_passthrough",
                len(batch),
                str(exc),
            )
            return self._fallback_on_failure(batch, context)

        stories, uncovered_ids, repeat_ids = validate_compression_output(
            resp.output, batch, forced_category=context.category
        )
        logger.info(
            "stage=llm_compress provider=%s model=%s stories=%d uncovered=%d "
            "input_tokens=%d output_tokens=%d",
            resp.provider,
            resp.model,
            len(stories),
            len(uncovered_ids),
            resp.input_tokens,
            resp.output_tokens,
        )
        return CompressionResult(
            stories=stories,
            uncovered_ids=uncovered_ids,
            repeat_ids=repeat_ids,
            models_used=f"compress:{resp.provider}/{resp.model}",
            prompt_version=PROMPT_VERSION,
            input_tokens=resp.input_tokens,
            output_tokens=resp.output_tokens,
        )

    def compress(self, batch: list[Article], context: CompressionContext) -> CompressionResult:
        """Compress batch via one or more chunked 'compress' LLM calls."""
        if not batch:
            return self._passthrough.compress(batch, context)
        if self._chunk_size <= 0 or len(batch) <= self._chunk_size:
            return self._compress_slice(batch, context)

        all_stories: list[Story] = []
        all_uncovered: list[int] = []
        all_repeats: list[int] = []
        all_deferred: list[int] = []
        total_in = 0
        total_out = 0
        last_models = "passthrough"
        for i in range(0, len(batch), self._chunk_size):
            chunk = batch[i : i + self._chunk_size]
            res = self._compress_slice(chunk, context)
            all_stories.extend(res.stories)
            all_uncovered.extend(res.uncovered_ids)
            all_repeats.extend(res.repeat_ids)
            all_deferred.extend(res.deferred_ids)
            total_in += res.input_tokens
            total_out += res.output_tokens
            last_models = res.models_used
        return CompressionResult(
            stories=all_stories,
            uncovered_ids=all_uncovered,
            repeat_ids=all_repeats,
            deferred_ids=all_deferred,
            models_used=last_models,
            prompt_version=PROMPT_VERSION,
            input_tokens=total_in,
            output_tokens=total_out,
        )


class MultiStageCompressor:
    """Two-stage compressor: Stage A triages/clusters; Stage B summarizes winning primaries."""

    def __init__(
        self,
        router: ModelRouter,
        *,
        min_bisect_size: int = 5,
        compress_chunk_size: int = 0,
        triage_lead_chars: int = 200,
        max_chars_per_article: int = 3000,
        triage_system_prompt: str | None = None,
        compress_system_prompt: str | None = None,
    ) -> None:
        self._router = router
        self._triage_lead_chars = triage_lead_chars
        self._max_chars_per_article = max_chars_per_article
        self._triage_system_prompt = triage_system_prompt or TRIAGE_SYSTEM
        self._single_pass = SinglePassCompressor(
            router,
            min_bisect_size=min_bisect_size,
            chunk_size=compress_chunk_size,
            max_chars_per_article=max_chars_per_article,
            system_prompt=compress_system_prompt,
        )
        self._passthrough = PassthroughCompressor()

    def compress(self, batch: list[Article], context: CompressionContext) -> CompressionResult:
        """Run Stage A triage then Stage B compress on winning primary articles."""
        if not batch:
            return self._passthrough.compress(batch, context)

        triage_provider = self._router.for_task("triage")
        logger.info("stage=llm_triage articles=%d", len(batch))
        triage_req: LLMRequest[TriageOutput] = LLMRequest(
            task="triage",
            system=self._triage_system_prompt,
            user=format_triage_user(batch, context, lead_chars=self._triage_lead_chars),
            output_schema=TriageOutput,
        )
        try:
            triage_resp = triage_provider.generate(triage_req)
        except LLMError as exc:
            logger.warning(
                "stage=llm_triage articles=%d error=%r action=fallback_single_pass",
                len(batch),
                str(exc),
            )
            return self._single_pass.compress(batch, context)

        clusters, repeat_ids = validate_triage_output(
            triage_resp.output, batch, default_category=context.category
        )
        logger.info(
            "stage=llm_triage provider=%s model=%s clusters=%d repeats=%d "
            "input_tokens=%d output_tokens=%d",
            triage_resp.provider,
            triage_resp.model,
            len(clusters),
            len(repeat_ids),
            triage_resp.input_tokens,
            triage_resp.output_tokens,
        )
        by_id = {a.id: a for a in batch}
        primary_articles: list[Article] = []
        cluster_groups: list[list[int]] = []
        cluster_by_primary: dict[int, list[int]] = {}
        for cluster in clusters:
            pid = cluster.primary_article_id
            if pid in by_id:
                primary_art = by_id[pid]
                cluster_by_primary[pid] = cluster.covered_article_ids
                cluster_groups.append(cluster.covered_article_ids)
                if len(cluster.covered_article_ids) > 1:
                    base_body = (
                        primary_art.extracted_text or primary_art.summary or primary_art.title
                    )[: self._max_chars_per_article]
                    extra_lines: list[str] = []
                    for sec_id in cluster.covered_article_ids:
                        if sec_id != pid and sec_id in by_id:
                            sec = by_id[sec_id]
                            sec_lead = (sec.summary or sec.extracted_text or "")[
                                : self._triage_lead_chars
                            ]
                            extra_lines.append(f"- Source #{sec.id} ({sec.title}): {sec_lead}")
                    if extra_lines:
                        merged_text = (
                            f"{base_body}\nRelated cluster sources (merge into this story):\n"
                            + "\n".join(extra_lines)
                        )
                        primary_art = primary_art.model_copy(update={"extracted_text": merged_text})
                primary_articles.append(primary_art)
        if not primary_articles:
            return CompressionResult(
                stories=[],
                uncovered_ids=[],
                repeat_ids=repeat_ids,
                models_used=f"triage:{triage_resp.provider}/{triage_resp.model}",
                prompt_version=PROMPT_VERSION,
                input_tokens=triage_resp.input_tokens,
                output_tokens=triage_resp.output_tokens,
            )

        stage_b_ctx = context.model_copy(
            update={"dedupe_groups": cluster_groups or context.dedupe_groups}
        )
        stage_b = self._single_pass.compress(primary_articles, stage_b_ctx)
        expanded_stories: list[Story] = []
        seen_expanded: set[int] = set()
        for story in stage_b.stories:
            expanded_ids: list[int] = []
            for aid in story.covered_article_ids:
                for cid in cluster_by_primary.get(aid, [aid]):
                    if cid in by_id and cid not in seen_expanded and cid not in expanded_ids:
                        expanded_ids.append(cid)
            if not expanded_ids:
                continue
            seen_expanded.update(expanded_ids)
            expanded_stories.append(story.model_copy(update={"covered_article_ids": expanded_ids}))
        expanded_stage_b_repeats: list[int] = []
        for rid in stage_b.repeat_ids:
            for cid in cluster_by_primary.get(rid, [rid]):
                if (
                    cid in by_id
                    and cid not in seen_expanded
                    and cid not in expanded_stage_b_repeats
                ):
                    expanded_stage_b_repeats.append(cid)
        expanded_deferred: list[int] = []
        for did in stage_b.deferred_ids:
            for cid in cluster_by_primary.get(did, [did]):
                if cid in by_id and cid not in seen_expanded and cid not in expanded_deferred:
                    expanded_deferred.append(cid)
        models_used = f"triage:{triage_resp.provider}/{triage_resp.model},{stage_b.models_used}"
        return CompressionResult(
            stories=expanded_stories,
            uncovered_ids=stage_b.uncovered_ids,
            repeat_ids=repeat_ids + expanded_stage_b_repeats,
            deferred_ids=expanded_deferred,
            models_used=models_used,
            prompt_version=PROMPT_VERSION,
            input_tokens=triage_resp.input_tokens + stage_b.input_tokens,
            output_tokens=triage_resp.output_tokens + stage_b.output_tokens,
        )


def compress_single_article(
    article: Article,
    *,
    provider: LLMProvider | None,
    system_prompt: str | None = None,
    output_language: str = "en",
    max_chars_per_article: int = 12000,
    source_name: str | None = None,
    category: str | None = None,
) -> tuple[str, str, str, int, int]:
    """Compress one article with optional LLM provider, falling back to passthrough text.

    Returns (compressed_text, provider_name, model_name, input_tokens, output_tokens).
    """
    fallback = (article.extracted_text or article.rss_text or article.summary or article.title)[
        :400
    ]
    if provider is None:
        return fallback, "passthrough", "passthrough", 0, 0
    req: LLMRequest[ArticleCompressionOutput] = LLMRequest(
        task="compress",
        system=(system_prompt or "").strip() or ARTICLE_COMPRESS_SYSTEM,
        user=format_single_article_user(
            article,
            output_language=output_language,
            max_chars_per_article=max_chars_per_article,
            source_name=source_name,
            category=category,
        ),
        output_schema=ArticleCompressionOutput,
    )
    try:
        resp = provider.generate(req)
        tldr = resp.output.tldr.strip()
        body = resp.output.body.strip()
        if not tldr and not body:
            text = fallback
        else:
            text = json.dumps(
                {"tldr": tldr or fallback, "body": body},
                ensure_ascii=False,
            )
        return text, resp.provider, resp.model, resp.input_tokens, resp.output_tokens
    except LLMError as exc:
        logger.warning(
            "stage=compress_article article_id=%d error=%r action=passthrough",
            article.id,
            str(exc),
        )
        return fallback, "passthrough", "passthrough", 0, 0
