"""End-to-end and step-by-step pipeline orchestration."""

import hashlib
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from rss_distill.config import (
    AppConfig,
    FeedConfig,
    effective_bootstrap_items,
    effective_processing_mode,
    effective_refresh_interval,
)
from rss_distill.core.canonical import article_uuid, canonicalize_url, hash_url, is_safe_http_url
from rss_distill.core.compression import PROMPT_VERSION, compress_single_article
from rss_distill.core.filters import classify_entry, is_after_target_day
from rss_distill.core.icons import (
    ICON_RETRY_HOURS,
    candidate_feed_icon_urls,
    classify_icon_spec,
    feed_icon_key,
    fetch_icon_bytes,
    icon_url_key,
)
from rss_distill.core.images import (
    dedupe_image_candidates,
    discover_page_image_candidates,
    fetch_article_image,
    image_url_dedup_key,
    is_duplicate_processed_image,
)
from rss_distill.domain import (
    Article,
    ArticleImageMeta,
    CleanupResult,
    CompressionContext,
    Feed,
    FeedEntry,
    ImageCandidate,
    Issue,
    NewArticle,
    ProcessedImage,
    Run,
    RunStatus,
    RunTrigger,
    Story,
)
from rss_distill.ports import (
    Clock,
    Compressor,
    ContentExtractor,
    Deduplicator,
    FeedParseError,
    FeedParser,
    HttpClient,
    HttpError,
    ImageProcessor,
    LLMProvider,
    PortError,
    Repository,
)

logger = logging.getLogger(__name__)
_RUN_LOCK = threading.Lock()
_ARTICLE_LOCKS_GUARD = threading.Lock()
_ARTICLE_LOCKS: dict[int, threading.Lock] = {}
_FEED_LOCKS_GUARD = threading.Lock()
_FEED_LOCKS: dict[int, threading.Lock] = {}
_REFRESHING_FEED_IDS: set[int] = set()


def _get_article_lock(article_id: int) -> threading.Lock:
    """Return a per-article lock to coalesce concurrent on-demand requests."""
    with _ARTICLE_LOCKS_GUARD:
        if len(_ARTICLE_LOCKS) > 512:
            stale = [aid for aid, lk in _ARTICLE_LOCKS.items() if not lk.locked()]
            for aid in stale:
                del _ARTICLE_LOCKS[aid]
        lock = _ARTICLE_LOCKS.get(article_id)
        if lock is None:
            lock = threading.Lock()
            _ARTICLE_LOCKS[article_id] = lock
        return lock


def _get_feed_lock(feed_id: int) -> threading.Lock:
    """Return a per-feed lock to coalesce concurrent refreshes of the same feed."""
    with _FEED_LOCKS_GUARD:
        lock = _FEED_LOCKS.get(feed_id)
        if lock is None:
            lock = threading.Lock()
            _FEED_LOCKS[feed_id] = lock
        return lock


def is_feed_refreshing(feed_id: int) -> bool:
    """Return True if the given feed currently has a refresh in progress."""
    with _FEED_LOCKS_GUARD:
        return feed_id in _REFRESHING_FEED_IDS


def get_refreshing_feed_ids() -> frozenset[int]:
    """Return the set of feed IDs currently refreshing."""
    with _FEED_LOCKS_GUARD:
        return frozenset(_REFRESHING_FEED_IDS)


def _mark_feed_refreshing(feed_id: int, active: bool) -> None:
    with _FEED_LOCKS_GUARD:
        if active:
            _REFRESHING_FEED_IDS.add(feed_id)
        else:
            _REFRESHING_FEED_IDS.discard(feed_id)


def is_run_in_progress() -> bool:
    """Return True if a pipeline run currently holds the run lock."""
    return _RUN_LOCK.locked()


def acquire_run_lock() -> bool:
    """Try to acquire the single-flight pipeline lock without blocking."""
    return _RUN_LOCK.acquire(blocking=False)


def release_run_lock() -> None:
    """Release the single-flight pipeline lock."""
    _RUN_LOCK.release()


def should_catch_up(
    repo: Repository,
    clock: Clock,
    interval_minutes: int,
    *,
    config: AppConfig | None = None,
) -> bool:
    """Return True if any feed (or the last successful run) is due for a catch-up run."""
    if config is not None and config.feeds:
        now = clock.now()
        feeds_by_url = {f.url: f for f in repo.list_feeds()}
        for feed_cfg in config.feeds:
            iv = effective_refresh_interval(feed_cfg, config)
            if iv <= 0:
                continue
            feed = feeds_by_url.get(feed_cfg.url)
            if feed is None or feed.last_checked_at is None:
                return True
            if (now - feed.last_checked_at) >= timedelta(minutes=iv):
                return True
        return False
    if interval_minutes <= 0:
        return False
    last_run = repo.get_last_successful_run()
    if last_run is None:
        return True
    ref_time = last_run.finished_at or last_run.started_at
    return (clock.now() - ref_time) >= timedelta(minutes=interval_minutes)


def _sync_feed_icon(
    feed: Feed,
    *,
    parsed_icon_url: str | None,
    site_url: str | None,
    feed_cfg: FeedConfig | None,
    config: AppConfig,
    now: datetime,
    http: HttpClient,
    repo: Repository,
    image_processor: ImageProcessor | None,
) -> None:
    """Cache any configured URL override and auto-discover the feed's icon if needed."""
    cached_keys = repo.list_cached_icon_keys()

    if feed_cfg is not None and feed_cfg.icon:
        classified = classify_icon_spec(feed_cfg.icon)
        if classified is not None and classified[0] == "url":
            override_url = classified[1]
            override_key = icon_url_key(override_url)
            if override_key not in cached_keys:
                fetched = fetch_icon_bytes(
                    override_url,
                    http,
                    max_bytes=config.extraction.max_image_bytes,
                    image_processor=image_processor,
                )
                if fetched is not None:
                    ct, data = fetched
                    repo.save_cached_icon(
                        override_key,
                        source_url=override_url,
                        content_type=ct,
                        data=data,
                        updated_at=now,
                    )

    has_cached_feed_icon = bool(feed.icon_key and feed.icon_key in cached_keys)
    declared_key = feed_icon_key(feed.id, parsed_icon_url) if parsed_icon_url else None
    needs_discovery = not has_cached_feed_icon or (
        declared_key is not None and feed.icon_key != declared_key
    )
    if not needs_discovery:
        return
    if (
        not has_cached_feed_icon
        and feed.icon_checked_at is not None
        and (now - feed.icon_checked_at) < timedelta(hours=ICON_RETRY_HOURS)
    ):
        return

    chosen_key: str | None = feed.icon_key if has_cached_feed_icon else None
    for candidate_url in candidate_feed_icon_urls(parsed_icon_url, site_url, feed.url):
        fetched = fetch_icon_bytes(
            candidate_url,
            http,
            max_bytes=config.extraction.max_image_bytes,
            image_processor=image_processor,
        )
        if fetched is None:
            continue
        ct, data = fetched
        chosen_key = feed_icon_key(feed.id, candidate_url)
        repo.save_cached_icon(
            chosen_key,
            source_url=candidate_url,
            content_type=ct,
            data=data,
            updated_at=now,
        )
        break
    repo.update_feed_icon(feed.id, icon_key=chosen_key, checked_at=now)


def _sync_configured_group_icons(
    *,
    config: AppConfig,
    now: datetime,
    http: HttpClient,
    repo: Repository,
    image_processor: ImageProcessor | None,
) -> None:
    """Cache any HTTP(S) URLs configured in config.group_icons if not yet stored."""
    if not config.group_icons:
        return
    cached_keys = repo.list_cached_icon_keys()
    for spec in config.group_icons.values():
        classified = classify_icon_spec(spec)
        if classified is None or classified[0] != "url":
            continue
        url = classified[1]
        key = icon_url_key(url)
        if key in cached_keys:
            continue
        fetched = fetch_icon_bytes(
            url,
            http,
            max_bytes=config.extraction.max_image_bytes,
            image_processor=image_processor,
        )
        if fetched is not None:
            ct, data = fetched
            repo.save_cached_icon(
                key,
                source_url=url,
                content_type=ct,
                data=data,
                updated_at=now,
            )
            cached_keys.add(key)


def _fetch_and_ingest_feed(
    feed: Feed,
    *,
    run_id: int,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    feed_parser: FeedParser,
    repo: Repository,
    image_processor: ImageProcessor | None = None,
) -> tuple[bool, int]:
    now = clock.now()
    feed_cfg_by_url = {f.url: f for f in config.feeds}
    feed_cfg = feed_cfg_by_url.get(feed.url)
    headers: dict[str, str] = {}
    if feed.etag:
        headers["If-None-Match"] = feed.etag
    if feed.last_modified:
        headers["If-Modified-Since"] = feed.last_modified

    try:
        resp = http.get(feed.url, headers=headers or None)
        if resp.status_code == 304:
            logger.info("run_id=%d stage=fetch feed=%r status=304", run_id, feed.name)
            repo.update_feed_fetch(
                feed.id,
                etag=feed.etag,
                last_modified=feed.last_modified,
                bootstrapped=feed.bootstrapped,
                consecutive_failures=0,
                last_error=None,
                last_checked_at=now,
            )
            _sync_feed_icon(
                feed,
                parsed_icon_url=None,
                site_url=None,
                feed_cfg=feed_cfg,
                config=config,
                now=now,
                http=http,
                repo=repo,
                image_processor=image_processor,
            )
            return True, 0
        if resp.status_code >= 400:
            raise HttpError(f"HTTP {resp.status_code} for {feed.url}")
        parsed = feed_parser.parse(resp.body, resp.final_url)
    except (HttpError, FeedParseError) as exc:
        logger.warning(
            "run_id=%d stage=fetch feed=%r url=%s error=%s", run_id, feed.name, feed.url, exc
        )
        repo.update_feed_fetch(
            feed.id,
            etag=feed.etag,
            last_modified=feed.last_modified,
            bootstrapped=feed.bootstrapped,
            consecutive_failures=feed.consecutive_failures + 1,
            last_error=str(exc),
            last_checked_at=now,
        )
        return False, 0

    feed_keywords = feed_cfg.blocked_keywords if feed_cfg else []
    feed_title_regex = feed_cfg.blocked_regex if feed_cfg else []
    all_keywords = [*config.filters.blocked_keywords, *feed_keywords]
    all_regex = config.filters.blocked_regex
    bootstrap_limit = (
        effective_bootstrap_items(feed_cfg, config)
        if feed_cfg is not None
        else config.reader.bootstrap_items_per_feed
    )
    feed_max_age_hours = feed_cfg.max_age_hours if feed_cfg is not None else None

    target_date = now.astimezone(UTC).date()
    new_items: list[NewArticle] = []
    rss_candidates_by_url_hash: dict[str, list[ImageCandidate]] = {}
    skipped_future = 0
    matched_day_idx = 0
    for entry in parsed.entries:
        if not entry.url:
            continue
        if is_after_target_day(entry.published_at, target_date):
            skipped_future += 1
            continue
        canon = canonicalize_url(entry.url)
        if not is_safe_http_url(canon):
            continue
        u_hash = hash_url(canon)
        if repo.is_article_known(feed.id, entry.guid, u_hash):
            continue
        status, reason = classify_entry(
            index=matched_day_idx,
            bootstrapped=feed.bootstrapped,
            bootstrap_items_per_feed=bootstrap_limit,
            published_at=entry.published_at,
            discovered_at=now,
            title=entry.title,
            summary=entry.summary,
            blocked_keywords=all_keywords,
            blocked_regex=all_regex,
            title_blocked_regex=feed_title_regex,
            max_age_hours=feed_max_age_hours,
        )
        if reason != "too_old":
            matched_day_idx += 1
        if entry.image_urls:
            rss_candidates_by_url_hash[u_hash] = list(entry.image_urls)
        elif entry.image_url:
            rss_candidates_by_url_hash[u_hash] = [ImageCandidate(url=entry.image_url)]
        new_items.append(
            NewArticle(
                feed_id=feed.id,
                guid=entry.guid,
                canonical_url=canon,
                url_hash=u_hash,
                uuid=article_uuid(canon),
                title=entry.title,
                summary=entry.summary,
                rss_content=entry.content,
                rss_text=entry.content or entry.summary,
                image_url=entry.image_url,
                published_at=entry.published_at,
                discovered_at=now,
                status=status,
                ignore_reason=reason,
            )
        )

    inserted = repo.insert_articles(new_items) if new_items else []
    pending_count = sum(1 for a in inserted if a.status == "pending")
    ignored_count = len(inserted) - pending_count
    reason_counts: dict[str, int] = {}
    for art in inserted:
        pub = art.published_at.isoformat() if art.published_at else "none"
        if art.status == "pending":
            logger.info(
                "run_id=%d stage=fetch_item article_id=%d feed=%r status=pending "
                "published=%s guid=%r title=%r url=%s",
                run_id,
                art.id,
                feed.name,
                pub,
                art.guid,
                art.title,
                art.canonical_url,
            )
        else:
            reason_key = art.ignore_reason or "unknown"
            reason_counts[reason_key] = reason_counts.get(reason_key, 0) + 1
            logger.debug(
                "run_id=%d stage=fetch_item article_id=%d feed=%r status=ignored "
                "reason=%s published=%s guid=%r title=%r",
                run_id,
                art.id,
                feed.name,
                reason_key,
                pub,
                art.guid,
                art.title,
            )
    reasons_str = " ".join(f"{k}={v}" for k, v in sorted(reason_counts.items()))
    logger.info(
        "run_id=%d stage=fetch feed=%r target_date=%s entries=%d new=%d "
        "pending=%d ignored=%d%s skipped_after_day=%d",
        run_id,
        feed.name,
        target_date.isoformat(),
        len(parsed.entries),
        len(inserted),
        pending_count,
        ignored_count,
        f" ({reasons_str})" if reasons_str else "",
        skipped_future,
    )
    repo.update_feed_fetch(
        feed.id,
        etag=resp.headers.get("etag", feed.etag),
        last_modified=resp.headers.get("last-modified", feed.last_modified),
        bootstrapped=True,
        consecutive_failures=0,
        last_error=None,
        last_checked_at=now,
    )
    _sync_feed_icon(
        feed,
        parsed_icon_url=parsed.icon_url,
        site_url=parsed.site_url,
        feed_cfg=feed_cfg,
        config=config,
        now=now,
        http=http,
        repo=repo,
        image_processor=image_processor,
    )
    _prefetch_feed_lead_images(
        inserted,
        config=config,
        http=http,
        repo=repo,
        image_processor=image_processor,
        rss_candidates_by_url_hash=rss_candidates_by_url_hash,
        allow_page_fallback=not bool(feed_cfg and feed_cfg.full_content_in_rss),
    )
    return True, len(inserted)


def fetch_stage(
    *,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    feed_parser: FeedParser,
    repo: Repository,
    run_id: int = 0,
    force: bool = False,
    skip_manual: bool = False,
    image_processor: ImageProcessor | None = None,
) -> tuple[int, int, int]:
    """Step 1: Fetch all due RSS/Atom feeds and persist new articles."""
    now = clock.now()
    feeds = [repo.upsert_feed(f.url, f.name, f.category) for f in config.feeds]
    feeds_ok = 0
    feeds_failed = 0
    new_articles = 0
    for feed_cfg, feed in zip(config.feeds, feeds, strict=True):
        interval = effective_refresh_interval(feed_cfg, config)
        if not force:
            if skip_manual and interval == 0:
                logger.info(
                    "run_id=%d stage=fetch feed=%r action=skip_manual",
                    run_id,
                    feed.name,
                )
                continue
            if (
                interval > 0
                and feed.last_checked_at is not None
                and (now - feed.last_checked_at) < timedelta(minutes=interval)
            ):
                logger.info(
                    "run_id=%d stage=fetch feed=%r action=skip_not_due interval_minutes=%d",
                    run_id,
                    feed.name,
                    interval,
                )
                continue
        lock = _get_feed_lock(feed.id)
        if not lock.acquire(blocking=False):
            logger.info(
                "run_id=%d stage=fetch feed=%r action=skip_already_refreshing",
                run_id,
                feed.name,
            )
            continue
        _mark_feed_refreshing(feed.id, True)
        try:
            ok, count = _fetch_and_ingest_feed(
                feed,
                run_id=run_id,
                config=config,
                clock=clock,
                http=http,
                feed_parser=feed_parser,
                repo=repo,
                image_processor=image_processor,
            )
        finally:
            _mark_feed_refreshing(feed.id, False)
            lock.release()
        if ok:
            feeds_ok += 1
        else:
            feeds_failed += 1
        new_articles += count
    _sync_configured_group_icons(
        config=config,
        now=now,
        http=http,
        repo=repo,
        image_processor=image_processor,
    )
    return feeds_ok, feeds_failed, new_articles


def extract_stage(
    *,
    config: AppConfig,
    http: HttpClient,
    extractor: ContentExtractor,
    repo: Repository,
    from_ts: datetime | None = None,
    to_ts: datetime | None = None,
    feed_id: int | None = None,
    run_id: int = 0,
    image_processor: ImageProcessor | None = None,
) -> list[Article]:
    """Step 2: Extract full article text for unextracted articles in [from_ts, to_ts]."""
    max_total = config.reader.max_articles_per_batch * config.reader.max_batches_per_run
    pending = repo.list_articles_in_range(
        from_ts=from_ts,
        to_ts=to_ts,
        feed_id=feed_id,
        only_unextracted=True,
        include_ignored=False,
        limit=max_total,
    )
    logger.info(
        "run_id=%d stage=extract pending=%d from_ts=%s to_ts=%s",
        run_id,
        len(pending),
        from_ts.isoformat() if from_ts else None,
        to_ts.isoformat() if to_ts else None,
    )

    full_rss_urls = {f.url for f in config.feeds if f.full_content_in_rss}
    feeds_by_id = {f.id: f for f in repo.list_feeds()}
    rss_only_feed_ids = {fid for fid, f in feeds_by_id.items() if f.url in full_rss_urls}

    extracted: list[Article] = []
    for art in pending:
        feed_name = (
            feeds_by_id[art.feed_id].name if art.feed_id in feeds_by_id else str(art.feed_id)
        )
        if art.extracted_text is not None:
            logger.info(
                "run_id=%d stage=extract article_id=%d feed=%r status=cached "
                "method=%s chars=%d title=%r",
                run_id,
                art.id,
                feed_name,
                art.extraction_method,
                len(art.extracted_text),
                art.title,
            )
            extracted.append(art)
            continue
        skip_http = art.feed_id in rss_only_feed_ids
        entry = FeedEntry(
            guid=art.guid,
            url="" if skip_http else art.canonical_url,
            title=art.title,
            summary=art.summary,
            content=art.rss_content,
            image_url=art.image_url,
            published_at=art.published_at,
        )
        res = extractor.extract(entry, http)
        resolved_image_url = res.image_url or art.image_url
        logger.info(
            "run_id=%d stage=extract article_id=%d feed=%r method=%s chars=%d "
            "rss_only=%s guid=%r title=%r url=%s",
            run_id,
            art.id,
            feed_name,
            res.method,
            len(res.text),
            skip_http,
            art.guid,
            art.title,
            art.canonical_url,
        )
        repo.update_article_extraction(
            art.id,
            extracted_text=res.text,
            extraction_method=res.method,
            attempts=art.attempts + 1,
            image_url=resolved_image_url,
        )
        has_image = art.has_image
        candidates = res.image_urls or (
            [ImageCandidate(url=resolved_image_url)] if resolved_image_url else []
        )
        if config.extraction.fetch_images and candidates:
            saved_imgs = cache_article_images(
                art.id,
                candidates,
                config=config,
                http=http,
                repo=repo,
                image_processor=image_processor,
            )
            if saved_imgs > 0:
                has_image = True
        extracted.append(
            art.model_copy(
                update={
                    "extracted_text": res.text,
                    "extraction_method": res.method,
                    "attempts": art.attempts + 1,
                    "image_url": resolved_image_url,
                    "has_image": has_image,
                }
            )
        )
    return extracted


def compress_articles_stage(
    *,
    config: AppConfig,
    clock: Clock,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    from_ts: datetime | None = None,
    to_ts: datetime | None = None,
    feed_id: int | None = None,
    run_id: int = 0,
) -> tuple[list[Article], int]:
    """Step 3: Compress each uncompressed article in [from_ts, to_ts] using per-feed settings."""
    max_total = config.reader.max_articles_per_batch * config.reader.max_batches_per_run
    candidates = repo.list_articles_in_range(
        from_ts=from_ts,
        to_ts=to_ts,
        feed_id=feed_id,
        only_uncompressed=True,
        include_ignored=False,
        limit=max_total,
    )
    logger.info(
        "run_id=%d stage=compress_articles candidates=%d from_ts=%s to_ts=%s",
        run_id,
        len(candidates),
        from_ts.isoformat() if from_ts else None,
        to_ts.isoformat() if to_ts else None,
    )
    feeds_by_id = {f.id: f for f in repo.list_feeds()}
    feed_cfg_by_url: dict[str, FeedConfig] = {f.url: f for f in config.feeds}

    compressed: list[Article] = []
    total_input_tokens = 0
    for art in candidates:
        feed = feeds_by_id.get(art.feed_id)
        feed_cfg = feed_cfg_by_url.get(feed.url) if feed else None
        provider = (
            provider_resolver(
                feed_cfg.compress_provider if feed_cfg else None,
                feed_cfg.compress_model if feed_cfg else None,
            )
            if provider_resolver is not None
            else None
        )
        prompt = (
            feed_cfg.compress_prompt
            if feed_cfg and feed_cfg.compress_prompt
            else config.llm.compress_system_prompt
        )
        comp_text, prov_name, model_name, in_tok, out_tok = compress_single_article(
            art,
            provider=provider,
            system_prompt=prompt,
            output_language=config.reader.output_language,
            max_chars_per_article=config.llm.prompt_max_chars_per_article,
            source_name=feed.name if feed else None,
            category=feed.category if feed else None,
        )
        now = clock.now()
        repo.update_article_compression(
            art.id,
            compressed_text=comp_text,
            compressed_at=now,
            provider=prov_name,
            model=model_name,
            input_tokens=in_tok,
            output_tokens=out_tok,
        )
        total_input_tokens += in_tok
        compressed.append(
            art.model_copy(
                update={
                    "compressed_text": comp_text,
                    "compressed_at": now,
                    "compression_provider": prov_name,
                    "compression_model": model_name,
                    "compression_input_tokens": in_tok,
                    "compression_output_tokens": out_tok,
                }
            )
        )
        logger.info(
            "run_id=%d stage=compress_article article_id=%d uuid=%s "
            "provider=%s model=%s tokens_in=%d",
            run_id,
            art.id,
            art.uuid,
            prov_name,
            model_name,
            in_tok,
        )
    return compressed, total_input_tokens


def compress_stage(
    *,
    config: AppConfig,
    clock: Clock,
    deduplicator: Deduplicator,
    compressor: Compressor,
    repo: Repository,
    run_id: int,
    extracted: list[Article] | None = None,
) -> tuple[Issue | None, int]:
    """Step 3: Deduplicate, compress newsletter sections by category, and commit Issue."""
    if extracted is None:
        max_total = config.reader.max_articles_per_batch * config.reader.max_batches_per_run
        extracted = repo.list_pending_articles(limit=max_total)

    since = clock.now() - timedelta(hours=config.dedupe.recent_window_hours)
    recent = repo.list_recent_delivered_articles(since)
    dedupe_res = deduplicator.dedupe(extracted, recent)
    logger.info(
        "run_id=%d stage=dedupe candidates=%d groups=%d repeats=%d",
        run_id,
        len(extracted),
        len(dedupe_res.groups),
        len(dedupe_res.repeat_ids),
    )
    if dedupe_res.repeat_ids:
        repo.mark_articles_ignored(dedupe_res.repeat_ids, "repeat")

    repeat_set = set(dedupe_res.repeat_ids)
    survivors = [a for a in extracted if a.id not in repeat_set][
        : config.reader.max_articles_per_batch
    ]
    if not survivors:
        logger.info("run_id=%d stage=compress batch=0 message='No new articles'", run_id)
        return None, 0

    feeds_by_id = {f.id: f for f in repo.list_feeds()}
    by_category: dict[str, list[Article]] = {}
    for art in survivors:
        feed = feeds_by_id.get(art.feed_id)
        category = feed.category if feed is not None else "General"
        by_category.setdefault(category, []).append(art)

    all_stories: list[Story] = []
    all_repeat_ids: list[int] = []
    all_deferred_ids: list[int] = []
    total_in = 0
    total_out = 0
    models_used_list: list[str] = []

    for category, cat_articles in by_category.items():
        logger.info(
            "run_id=%d stage=compress category=%r articles=%d article_ids=%s",
            run_id,
            category,
            len(cat_articles),
            [a.id for a in cat_articles],
        )
        comp_res = compressor.compress(
            cat_articles,
            CompressionContext(
                output_language=config.reader.output_language,
                category=category,
                recent_headlines=[a.title for a in recent],
                dedupe_groups=dedupe_res.groups,
            ),
        )
        all_stories.extend(comp_res.stories)
        all_repeat_ids.extend(comp_res.repeat_ids)
        all_deferred_ids.extend(comp_res.deferred_ids)
        total_in += comp_res.input_tokens
        total_out += comp_res.output_tokens
        if comp_res.models_used not in models_used_list:
            models_used_list.append(comp_res.models_used)

    models_summary = ";".join(models_used_list) or "passthrough"
    logger.info(
        "run_id=%d stage=compress stories=%d repeats=%d deferred=%d "
        "models=%s input_tokens=%d output_tokens=%d",
        run_id,
        len(all_stories),
        len(all_repeat_ids),
        len(all_deferred_ids),
        models_summary,
        total_in,
        total_out,
    )
    issue: Issue | None = None
    with repo.transaction():
        if all_repeat_ids:
            repo.mark_articles_ignored(all_repeat_ids, "repeat")
        if all_deferred_ids:
            repo.increment_article_attempts(all_deferred_ids)
        if all_stories:
            issue = repo.create_issue(
                run_id=run_id,
                created_at=clock.now(),
                stories=all_stories,
                provider=models_summary,
                model=models_summary,
                prompt_version=PROMPT_VERSION,
                input_tokens=total_in,
                output_tokens=total_out,
            )
            pruned = repo.prune_old_issues(config.reader.max_issues_retained)
            logger.info(
                "run_id=%d stage=commit issue_id=%d stories=%d pruned_issues=%d",
                run_id,
                issue.id,
                issue.story_count,
                pruned,
            )
    return issue, total_in


def run_retention_cleanup(
    *,
    config: AppConfig,
    clock: Clock,
    repo: Repository,
) -> CleanupResult:
    """Execute bounded DB retention cleanup (issues, runs, article text/images, old rows)."""
    now = clock.now()
    with repo.transaction():
        pruned_issues = repo.prune_old_issues(config.reader.max_issues_retained)
        pruned_runs = repo.prune_old_runs(config.retention.max_runs_retained)
        pruned_text = 0
        if config.retention.prune_text_after_days > 0:
            cutoff = now - timedelta(days=config.retention.prune_text_after_days)
            pruned_text = repo.prune_article_text(cutoff)
        deleted_articles = 0
        if config.retention.delete_articles_after_days > 0:
            cutoff = now - timedelta(days=config.retention.delete_articles_after_days)
            deleted_articles = repo.delete_old_articles(cutoff)
        repo.prune_expired_auth_records(now)
    logger.info(
        "stage=cleanup pruned_text=%d deleted_articles=%d pruned_runs=%d pruned_issues=%d",
        pruned_text,
        deleted_articles,
        pruned_runs,
        pruned_issues,
    )
    return CleanupResult(
        pruned_article_text=pruned_text,
        deleted_articles=deleted_articles,
        pruned_runs=pruned_runs,
        pruned_issues=pruned_issues,
    )


def refresh_feed(
    feed_cfg: FeedConfig,
    *,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    feed_parser: FeedParser,
    extractor: ContentExtractor,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    image_processor: ImageProcessor | None = None,
    force: bool = True,
    skip_manual: bool = False,
    run_id: int = 0,
) -> tuple[Feed, bool, int, int]:
    """Fetch and optionally process a single feed according to its per-feed settings."""
    feed = repo.upsert_feed(feed_cfg.url, feed_cfg.name, feed_cfg.category)
    lock = _get_feed_lock(feed.id)
    if not lock.acquire(blocking=False):
        return feed, True, 0, 0
    _mark_feed_refreshing(feed.id, True)
    try:
        now = clock.now()
        interval = effective_refresh_interval(feed_cfg, config)
        if not force:
            if skip_manual and interval == 0:
                return feed, True, 0, 0
            if (
                interval > 0
                and feed.last_checked_at is not None
                and (now - feed.last_checked_at) < timedelta(minutes=interval)
            ):
                return feed, True, 0, 0

        ok, new_count = _fetch_and_ingest_feed(
            feed,
            run_id=run_id,
            config=config,
            clock=clock,
            http=http,
            feed_parser=feed_parser,
            repo=repo,
            image_processor=image_processor,
        )
        total_tokens = 0
        if ok:
            mode = effective_processing_mode(feed_cfg, config)
            if mode in {"extract", "compress"}:
                extract_stage(
                    config=config,
                    http=http,
                    extractor=extractor,
                    repo=repo,
                    feed_id=feed.id,
                    run_id=run_id,
                    image_processor=image_processor,
                )
            if mode == "compress":
                _comp, total_tokens = compress_articles_stage(
                    config=config,
                    clock=clock,
                    repo=repo,
                    provider_resolver=provider_resolver,
                    feed_id=feed.id,
                    run_id=run_id,
                )
        updated_feed = repo.upsert_feed(feed_cfg.url, feed_cfg.name, feed_cfg.category)
        return updated_feed, ok, new_count, total_tokens
    finally:
        _mark_feed_refreshing(feed.id, False)
        lock.release()


def run_once(
    *,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    feed_parser: FeedParser,
    extractor: ContentExtractor,
    deduplicator: Deduplicator,
    compressor: Compressor,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    image_processor: ImageProcessor | None = None,
    trigger: RunTrigger = "cli",
    force: bool = False,
    skip_manual: bool = False,
) -> tuple[Run, Issue | None] | None:
    """Execute one full pipeline run (per-feed fetch -> optional extract/compress)."""
    _ = (deduplicator, compressor)
    if not _RUN_LOCK.acquire(blocking=False):
        logger.warning("stage=lock message='Another run is already in progress'")
        return None
    try:
        started_at = clock.now()
        run = repo.create_run(trigger, started_at)
        logger.info("run_id=%d stage=start trigger=%s feeds=%d", run.id, trigger, len(config.feeds))
        total_input_tokens = 0
        try:
            feeds_ok, feeds_failed, new_articles = fetch_stage(
                config=config,
                clock=clock,
                http=http,
                feed_parser=feed_parser,
                repo=repo,
                run_id=run.id,
                force=force,
                skip_manual=skip_manual,
                image_processor=image_processor,
            )
            feeds_by_url = {f.url: f for f in repo.list_feeds()}
            for feed_cfg in config.feeds:
                mode = effective_processing_mode(feed_cfg, config)
                if mode == "on_demand":
                    continue
                feed = feeds_by_url.get(feed_cfg.url)
                if feed is None:
                    continue
                extract_stage(
                    config=config,
                    http=http,
                    extractor=extractor,
                    repo=repo,
                    feed_id=feed.id,
                    run_id=run.id,
                    image_processor=image_processor,
                )
                if mode == "compress":
                    _compressed, tok = compress_articles_stage(
                        config=config,
                        clock=clock,
                        repo=repo,
                        provider_resolver=provider_resolver,
                        feed_id=feed.id,
                        run_id=run.id,
                    )
                    total_input_tokens += tok
            issue: Issue | None = None
        except Exception as exc:
            logger.exception("run_id=%d stage=error error=%s", run.id, exc)
            repo.finish_run(
                run.id,
                finished_at=clock.now(),
                status="failed",
                feeds_ok=0,
                feeds_failed=0,
                new_articles=0,
                llm_input_tokens=0,
                error=str(exc),
            )
            raise

        status: RunStatus = "ok"
        if feeds_failed > 0 and feeds_ok == 0 and config.feeds:
            status = "failed"
        elif feeds_failed > 0:
            status = "partial"

        finished_at = clock.now()
        repo.finish_run(
            run.id,
            finished_at=finished_at,
            status=status,
            feeds_ok=feeds_ok,
            feeds_failed=feeds_failed,
            new_articles=new_articles,
            llm_input_tokens=total_input_tokens,
            error=None,
        )
        run_retention_cleanup(config=config, clock=clock, repo=repo)
        logger.info(
            "run_id=%d stage=finish status=%s feeds_ok=%d feeds_failed=%d "
            "new_articles=%d issue_id=%s llm_input_tokens=%d",
            run.id,
            status,
            feeds_ok,
            feeds_failed,
            new_articles,
            issue.id if issue else None,
            total_input_tokens,
        )
        final_run = run.model_copy(
            update={
                "finished_at": finished_at,
                "status": status,
                "feeds_ok": feeds_ok,
                "feeds_failed": feeds_failed,
                "new_articles": new_articles,
                "llm_input_tokens": total_input_tokens,
            }
        )
        return final_run, issue
    finally:
        _RUN_LOCK.release()


def _download_and_process_image(
    cand: ImageCandidate,
    *,
    config: AppConfig,
    http: HttpClient,
    image_processor: ImageProcessor | None,
) -> ProcessedImage | None:
    """Download and normalize/filter a single candidate image."""
    fetched = fetch_article_image(
        cand.url,
        http,
        max_bytes=config.extraction.max_image_bytes,
    )
    if fetched is None:
        return None
    content_type, data = fetched
    if image_processor is not None:
        return image_processor.process_article_image(
            data,
            content_type,
            min_dimension=config.extraction.min_image_dimension,
        )
    return ProcessedImage(
        content_type=content_type,
        data=data,
        width=0,
        height=0,
        content_hash=hashlib.sha256(data).hexdigest(),
        phash="",
    )


def _prefetch_feed_lead_images(
    inserted: list[Article],
    *,
    config: AppConfig,
    http: HttpClient,
    repo: Repository,
    image_processor: ImageProcessor | None = None,
    rss_candidates_by_url_hash: dict[str, list[ImageCandidate]] | None = None,
    allow_page_fallback: bool = True,
) -> int:
    """Download 1 lead thumbnail for each newly inserted pending article."""
    if not config.extraction.fetch_images or not config.extraction.fetch_images_on_feed_fetch:
        return 0
    targets = [a for a in inserted if a.status == "pending" and not a.has_image]
    if not targets:
        return 0

    rss_map = rss_candidates_by_url_hash or {}
    locks_guard = threading.Lock()
    host_locks: dict[str, threading.Lock] = {}

    def _host_lock(url: str) -> threading.Lock:
        host = urlparse(url).netloc.lower() or "_"
        with locks_guard:
            lock = host_locks.get(host)
            if lock is None:
                lock = threading.Lock()
                host_locks[host] = lock
            return lock

    def _try_first_valid(
        candidates: list[ImageCandidate],
        article_id: int,
    ) -> tuple[ImageCandidate, ProcessedImage] | None:
        for cand in dedupe_image_candidates(candidates, max_count=5):
            try:
                proc = _download_and_process_image(
                    cand,
                    config=config,
                    http=http,
                    image_processor=image_processor,
                )
            except Exception as exc:
                logger.warning(
                    "stage=feed_prefetch_image article_id=%d url=%s error=%s",
                    article_id,
                    cand.url,
                    exc,
                )
                continue
            if proc is not None:
                return cand, proc
        return None

    def _worker(art: Article) -> tuple[Article, ImageCandidate | None, ProcessedImage | None]:
        rss_cands = list(rss_map.get(art.url_hash) or ())
        if not rss_cands and art.image_url:
            rss_cands = [ImageCandidate(url=art.image_url)]
        match = _try_first_valid(rss_cands, art.id) if rss_cands else None
        if match is None and allow_page_fallback and art.canonical_url:
            with _host_lock(art.canonical_url):
                page_cands = discover_page_image_candidates(
                    art.canonical_url,
                    http,
                    min_dim=config.extraction.min_image_dimension,
                )
            if page_cands:
                match = _try_first_valid(page_cands, art.id)
        if match is None:
            return art, None, None
        return art, match[0], match[1]

    saved = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, targets))
    for art, cand, proc in results:
        if cand is None or proc is None:
            continue
        repo.save_article_image(
            art.id,
            source_url=cand.url,
            content_type=proc.content_type,
            data=proc.data,
            position=0,
            alt_text=cand.alt,
            width=proc.width or None,
            height=proc.height or None,
            content_hash=proc.content_hash,
            phash=proc.phash,
        )
        saved += 1
    logger.info("stage=feed_prefetch_images targets=%d saved=%d", len(targets), saved)
    return saved


def cache_article_images(
    article_id: int,
    candidates: list[ImageCandidate],
    *,
    config: AppConfig,
    http: HttpClient,
    repo: Repository,
    image_processor: ImageProcessor | None = None,
    max_images: int | None = None,
) -> int:
    """Download, filter, deduplicate, and store up to max_images for an article."""
    if not config.extraction.fetch_images or not candidates:
        return 0
    cap = max_images if max_images is not None else config.extraction.max_images_per_article
    existing = list(repo.list_article_images_meta(article_id))
    if len(existing) >= cap:
        return 0
    existing_keys = {image_url_dedup_key(img.source_url) for img in existing}
    filtered = dedupe_image_candidates(candidates, max_count=cap * 2)
    next_pos = max((img.position for img in existing), default=-1) + 1
    saved_count = 0

    for cand in filtered:
        if len(existing) >= cap:
            break
        key = image_url_dedup_key(cand.url)
        if key in existing_keys:
            continue
        try:
            proc = _download_and_process_image(
                cand,
                config=config,
                http=http,
                image_processor=image_processor,
            )
            if proc is None:
                continue
            if is_duplicate_processed_image(proc, existing):
                continue
            img_id = repo.save_article_image(
                article_id,
                source_url=cand.url,
                content_type=proc.content_type,
                data=proc.data,
                position=next_pos,
                alt_text=cand.alt,
                width=proc.width or None,
                height=proc.height or None,
                content_hash=proc.content_hash,
                phash=proc.phash,
            )
            existing.append(
                ArticleImageMeta(
                    id=img_id,
                    article_id=article_id,
                    position=next_pos,
                    source_url=cand.url,
                    alt_text=cand.alt,
                    width=proc.width or None,
                    height=proc.height or None,
                    content_type=proc.content_type,
                    size_bytes=len(proc.data),
                    content_hash=proc.content_hash,
                    phash=proc.phash,
                )
            )
            existing_keys.add(key)
            next_pos += 1
            saved_count += 1
        except Exception as exc:
            logger.warning(
                "stage=on_demand_image article_id=%d url=%s error=%s",
                article_id,
                cand.url,
                exc,
            )
    return saved_count


def cache_article_image(
    article_id: int,
    image_url: str,
    *,
    config: AppConfig,
    http: HttpClient,
    repo: Repository,
    image_processor: ImageProcessor | None = None,
) -> bool:
    """Download, optionally resize/encode, and store a lead image for an article."""
    if not image_url:
        return False
    return (
        cache_article_images(
            article_id,
            [ImageCandidate(url=image_url)],
            config=config,
            http=http,
            repo=repo,
            image_processor=image_processor,
            max_images=1,
        )
        > 0
    )


def _extract_article_text(
    art: Article,
    *,
    config: AppConfig,
    http: HttpClient,
    extractor: ContentExtractor,
    repo: Repository,
) -> tuple[Article, list[ImageCandidate]]:
    """Extract text and candidate image URLs for a single unextracted article."""
    if art.extracted_text is not None:
        fallback = [ImageCandidate(url=art.image_url)] if art.image_url else []
        return art, fallback
    full_rss_urls = {f.url for f in config.feeds if f.full_content_in_rss}
    feeds_by_id = {f.id: f for f in repo.list_feeds()}
    feed = feeds_by_id.get(art.feed_id)
    skip_http = bool(feed and feed.url in full_rss_urls)
    entry = FeedEntry(
        guid=art.guid,
        url="" if skip_http else art.canonical_url,
        title=art.title,
        summary=art.summary,
        content=art.rss_content,
        image_url=art.image_url,
        published_at=art.published_at,
    )
    res = extractor.extract(entry, http)
    resolved_image_url = res.image_url or art.image_url
    candidates = list(res.image_urls)
    if not candidates and resolved_image_url:
        candidates = [ImageCandidate(url=resolved_image_url)]
    logger.info(
        "stage=on_demand_extract article_id=%d method=%s chars=%d rss_only=%s",
        art.id,
        res.method,
        len(res.text),
        skip_http,
    )
    repo.update_article_extraction(
        art.id,
        extracted_text=res.text,
        extraction_method=res.method,
        attempts=art.attempts + 1,
        image_url=resolved_image_url,
    )
    updated = art.model_copy(
        update={
            "extracted_text": res.text,
            "extraction_method": res.method,
            "attempts": art.attempts + 1,
            "image_url": resolved_image_url,
        }
    )
    return updated, candidates


def _compress_loaded_article(
    art: Article,
    *,
    config: AppConfig,
    clock: Clock,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    force: bool = False,
) -> Article:
    """Compress a single article if not already compressed (or forced) and persist it."""
    if art.compressed_text is not None and not force:
        return art
    feeds_by_id = {f.id: f for f in repo.list_feeds()}
    feed_cfg_by_url: dict[str, FeedConfig] = {f.url: f for f in config.feeds}
    feed = feeds_by_id.get(art.feed_id)
    feed_cfg = feed_cfg_by_url.get(feed.url) if feed else None
    provider = (
        provider_resolver(
            feed_cfg.compress_provider if feed_cfg else None,
            feed_cfg.compress_model if feed_cfg else None,
        )
        if provider_resolver is not None
        else None
    )
    prompt = (
        feed_cfg.compress_prompt
        if feed_cfg and feed_cfg.compress_prompt
        else config.llm.compress_system_prompt
    )
    comp_text, prov_name, model_name, in_tok, out_tok = compress_single_article(
        art,
        provider=provider,
        system_prompt=prompt,
        output_language=config.reader.output_language,
        max_chars_per_article=config.llm.prompt_max_chars_per_article,
        source_name=feed.name if feed else None,
        category=feed.category if feed else None,
    )
    now = clock.now()
    repo.update_article_compression(
        art.id,
        compressed_text=comp_text,
        compressed_at=now,
        provider=prov_name,
        model=model_name,
        input_tokens=in_tok,
        output_tokens=out_tok,
    )
    logger.info(
        "stage=on_demand_compress article_id=%d provider=%s model=%s tokens_in=%d",
        art.id,
        prov_name,
        model_name,
        in_tok,
    )
    return art.model_copy(
        update={
            "compressed_text": comp_text,
            "compressed_at": now,
            "compression_provider": prov_name,
            "compression_model": model_name,
            "compression_input_tokens": in_tok,
            "compression_output_tokens": out_tok,
        }
    )


def extract_single_article(
    article_id: int,
    *,
    config: AppConfig,
    http: HttpClient,
    extractor: ContentExtractor,
    repo: Repository,
    image_processor: ImageProcessor | None = None,
    fetch_image: bool = True,
) -> Article | None:
    """Extract text (and optionally images) for one article on demand."""
    with _get_article_lock(article_id):
        art = repo.get_article(article_id)
        if art is None:
            return None
        updated, candidates = _extract_article_text(
            art, config=config, http=http, extractor=extractor, repo=repo
        )
        if fetch_image and config.extraction.fetch_images and candidates:
            saved_count = cache_article_images(
                updated.id,
                candidates,
                config=config,
                http=http,
                repo=repo,
                image_processor=image_processor,
            )
            if saved_count > 0:
                updated = updated.model_copy(update={"has_image": True})
        return repo.get_article(updated.id) or updated


def _extract_and_compress_locked(
    art: Article,
    *,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    extractor: ContentExtractor,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    image_processor: ImageProcessor | None = None,
    force: bool = False,
) -> Article:
    """Extract, cache images, and compress an article while holding its lock."""
    updated, candidates = _extract_article_text(
        art, config=config, http=http, extractor=extractor, repo=repo
    )
    should_fetch_images = bool(
        not force
        and config.extraction.fetch_images
        and candidates
        and (not updated.has_image or len(candidates) > 1 or art.extracted_text is None)
    )
    if should_fetch_images:
        with ThreadPoolExecutor(max_workers=1) as pool:
            img_future = pool.submit(
                cache_article_images,
                updated.id,
                candidates,
                config=config,
                http=http,
                repo=repo,
                image_processor=image_processor,
            )
            updated = _compress_loaded_article(
                updated,
                config=config,
                clock=clock,
                repo=repo,
                provider_resolver=provider_resolver,
                force=force,
            )
            if img_future.result() > 0:
                updated = updated.model_copy(update={"has_image": True})
    else:
        updated = _compress_loaded_article(
            updated,
            config=config,
            clock=clock,
            repo=repo,
            provider_resolver=provider_resolver,
            force=force,
        )
    return repo.get_article(updated.id) or updated


def extract_and_compress_article(
    article_id: int,
    *,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    extractor: ContentExtractor,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    image_processor: ImageProcessor | None = None,
    force: bool = False,
) -> Article | None:
    """Extract, compress, and cache lead image in parallel for one article on demand."""
    with _get_article_lock(article_id):
        art = repo.get_article(article_id)
        if art is None:
            return None
        return _extract_and_compress_locked(
            art,
            config=config,
            clock=clock,
            http=http,
            extractor=extractor,
            repo=repo,
            provider_resolver=provider_resolver,
            image_processor=image_processor,
            force=force,
        )


def save_article_for_later(
    article_id: int,
    *,
    config: AppConfig,
    clock: Clock,
    http: HttpClient,
    extractor: ContentExtractor,
    repo: Repository,
    provider_resolver: Callable[[str | None, str | None], LLMProvider | None] | None = None,
    image_processor: ImageProcessor | None = None,
    user_id: int | None = None,
) -> tuple[Article | None, str | None]:
    """Mark an article saved, then extract, cache image, and compress it."""
    with _get_article_lock(article_id):
        art = repo.get_article(article_id, user_id=user_id)
        if art is None:
            return None, None
        if art.saved_at is None:
            with repo.transaction():
                saved = repo.set_article_saved(article_id, clock.now(), user_id=user_id)
            if saved is not None:
                art = saved
        try:
            updated = _extract_and_compress_locked(
                art,
                config=config,
                clock=clock,
                http=http,
                extractor=extractor,
                repo=repo,
                provider_resolver=provider_resolver,
                image_processor=image_processor,
            )
            return repo.get_article(article_id, user_id=user_id) or updated, None
        except PortError as exc:
            logger.warning(
                "stage=save_article article_id=%d error=%s action=kept_saved",
                article_id,
                exc,
            )
            return art, f"Saved, but extract/compress failed: {exc}"
