"""FastAPI web routes, lifespan, auth, diagnostics, and registry-driven UI."""

import asyncio
import html as html_lib
import json
import logging
import re
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from pydantic import BeforeValidator, ValidationError

from rss_distill.adapters.auth_argon2 import Argon2PasswordHasher
from rss_distill.config import (
    AppConfig,
    FeedConfig,
    FeedProcessingMode,
    effective_processing_mode,
    effective_refresh_interval,
    is_config_writable,
    load_config,
    min_active_refresh_interval,
    planned_next_run_at,
    resolve_config_path,
    save_config,
    validate_icon_spec,
)
from rss_distill.container import AppContainer, rebuild_for_config
from rss_distill.core.icons import (
    ICON_KEY_RE,
    classify_icon_spec,
    fetch_icon_bytes,
    icon_upload_key,
    icon_url_key,
    prepare_icon_bytes,
    resolve_feed_icon,
    resolve_group_icon,
)
from rss_distill.domain import (
    Article,
    ArticleSortOrder,
    ArticlesView,
    ArticlesViewMode,
    AutoMarkReadMode,
    Feed,
    FeedArticleCounts,
    FeedArticleSummary,
    MobileAfterMarkRead,
    ResolvedIcon,
    RunTrigger,
    ShareButtonAction,
)
from rss_distill.logging_config import format_logs_text, set_log_level
from rss_distill.pipeline import (
    extract_and_distill_article,
    extract_single_article,
    is_feed_refreshing,
    is_run_in_progress,
    refresh_feed,
    run_once,
    run_retention_cleanup,
    save_article_for_later,
    should_catch_up,
)
from rss_distill.settings_schema import (
    apply_articles_settings_updates,
    apply_form_updates,
    get_section,
    sections_for_role,
)
from rss_distill.web_auth import (
    build_security_context,
    build_users_context,
    current_csp_nonce,
    current_csrf_token,
    current_session,
    current_user,
    current_user_id,
    register_auth,
)
from rss_distill.web_forms import ParsedForm, parse_form_body
from rss_distill.web_security import (
    SlidingWindowRateLimiter,
    build_diagnostics_view,
    build_header_status,
    build_health_status,
    ensure_default_admin,
    require_secret_cipher,
    safe_local_redirect,
    write_bootstrap_credentials_file,
)

logger = logging.getLogger(__name__)


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_STATIC_DIR = Path(__file__).parent / "adapters" / "static"
_STATIC_ASSETS: dict[str, tuple[str, str, dict[str, str]]] = {
    "/favicon.svg": ("favicon.svg", "image/svg+xml", {"Cache-Control": "public, max-age=604800"}),
    "/favicon.ico": ("favicon.ico", "image/x-icon", {"Cache-Control": "public, max-age=604800"}),
    "/favicon-32x32.png": (
        "favicon-32x32.png",
        "image/png",
        {"Cache-Control": "public, max-age=604800"},
    ),
    "/apple-touch-icon.png": (
        "apple-touch-icon.png",
        "image/png",
        {"Cache-Control": "public, max-age=604800"},
    ),
    "/icon-192.png": ("icon-192.png", "image/png", {"Cache-Control": "public, max-age=604800"}),
    "/icon-512.png": ("icon-512.png", "image/png", {"Cache-Control": "public, max-age=604800"}),
    "/icon-maskable-192.png": (
        "icon-maskable-192.png",
        "image/png",
        {"Cache-Control": "public, max-age=604800"},
    ),
    "/icon-maskable-512.png": (
        "icon-maskable-512.png",
        "image/png",
        {"Cache-Control": "public, max-age=604800"},
    ),
    "/site.webmanifest": (
        "site.webmanifest",
        "application/manifest+json",
        {"Cache-Control": "no-cache"},
    ),
    "/sw.js": (
        "sw.js",
        "application/javascript; charset=utf-8",
        {"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    ),
}


def _strip_html_plain(raw: str) -> str:
    text = _HTML_TAG_RE.sub(" ", raw)
    text = html_lib.unescape(text)
    if "<" in text and ">" in text:
        text = _HTML_TAG_RE.sub(" ", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _build_article_excerpt(
    art: Article,
    max_chars: int = 160,
    *,
    enabled: bool = True,
) -> str | None:
    """Return a plain-text preview snippet (preferring cached TL;DR over RSS text) when enabled."""
    if not enabled:
        return None
    candidate = ""
    if art.distilled_text:
        dist = art.distilled_text.strip()
        if dist.startswith("{"):
            try:
                parsed = json.loads(dist)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                if isinstance(parsed.get("tldr"), str) and parsed["tldr"].strip():
                    candidate = parsed["tldr"]
                elif isinstance(parsed.get("body"), str) and parsed["body"].strip():
                    candidate = parsed["body"]
        if not candidate:
            candidate = dist
    if not candidate:
        candidate = art.rss_text or art.summary or art.extracted_text or ""
    if not candidate:
        return None
    cleaned = _strip_html_plain(candidate)
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = cleaned[: max_chars - 1].rsplit(" ", 1)[0].rstrip(".,;:")
    return f"{cutoff or cleaned[: max_chars - 1]}…"


_BACKUP_NAME_RE = re.compile(r"config\.\d{8}T\d{6}Z\.yaml")


def _effective_reader_prefs(
    cur: AppContainer, uid: int | None
) -> tuple[bool, AutoMarkReadMode, int, MobileAfterMarkRead, ShareButtonAction]:
    prefs = cur.repository.get_user_preferences(uid) if uid is not None else None
    r = cur.config.reader
    if prefs is None:
        return (
            r.show_article_preview,
            r.auto_mark_read_mode,
            r.auto_mark_read_delay_seconds,
            r.mobile_after_mark_read,
            r.share_button_action,
        )
    return (
        prefs.show_article_preview
        if prefs.show_article_preview is not None
        else r.show_article_preview,
        prefs.auto_mark_read_mode
        if prefs.auto_mark_read_mode is not None
        else r.auto_mark_read_mode,
        prefs.auto_mark_read_delay_seconds
        if prefs.auto_mark_read_delay_seconds is not None
        else r.auto_mark_read_delay_seconds,
        prefs.mobile_after_mark_read
        if prefs.mobile_after_mark_read is not None
        else r.mobile_after_mark_read,
        prefs.share_button_action
        if prefs.share_button_action is not None
        else r.share_button_action,
    )


def _list_backups(config_path: Path) -> list[str]:
    history_dir = config_path.parent / "history"
    if not history_dir.exists():
        return []
    return [f.name for f in sorted(history_dir.glob("config.*.yaml"), reverse=True)[:20]]


async def _read_parsed_form(request: Request) -> ParsedForm:
    raw_body = await request.body()
    content_type = request.headers.get("content-type", "")
    return parse_form_body(content_type, raw_body)


async def _read_form(request: Request) -> dict[str, str]:
    return (await _read_parsed_form(request)).fields


def _parse_dt_input(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _resolve_sort_order(raw: str | None) -> ArticleSortOrder:
    return "newest" if (raw or "").strip().lower() == "newest" else "oldest"


def _resolve_article_window(
    from_raw: str | None,
    to_raw: str | None,
    preset: str | None,
    now: datetime,
) -> tuple[datetime | None, datetime | None, str]:
    from_ts = _parse_dt_input(from_raw)
    to_ts = _parse_dt_input(to_raw)
    if from_ts is not None or to_ts is not None:
        return from_ts, to_ts, "custom"
    p = (preset or "all").lower()
    if p == "today":
        start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        return start, None, "today"
    if p == "24h":
        return now - timedelta(hours=24), None, "24h"
    if p == "7d":
        return now - timedelta(days=7), None, "7d"
    return None, None, "all"


def _parse_optional_int(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    return int(text)


def _empty_str_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


OptionalIntQuery = Annotated[int | None, BeforeValidator(_empty_str_to_none)]


def _parse_optional_processing_mode(raw: str | None) -> FeedProcessingMode | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text not in {"on_demand", "extract", "distill"}:
        raise ValueError(f"Invalid processing mode '{text}'")
    return cast(FeedProcessingMode, text)


def _sync_ingest_job_interval(config: AppConfig) -> AppConfig:
    min_iv = min_active_refresh_interval(config)
    if min_iv < 1:
        return config
    synced_jobs = [
        job.model_copy(update={"interval_minutes": min_iv}) if job.name == "ingest" else job
        for job in config.scheduler.jobs
    ]
    return config.model_copy(
        update={"scheduler": config.scheduler.model_copy(update={"jobs": synced_jobs})}
    )


def _run_pipeline_sync(
    container: AppContainer,
    trigger: RunTrigger,
    *,
    force: bool = False,
    skip_manual: bool = False,
) -> None:
    try:
        run_once(
            config=container.config,
            clock=container.clock,
            http=container.http,
            feed_parser=container.feed_parser,
            extractor=container.extractor,
            deduplicator=container.deduplicator,
            distiller=container.distiller,
            repo=container.repository,
            provider_resolver=container.distill_provider_resolver,
            image_processor=container.image_processor,
            trigger=trigger,
            force=force,
            skip_manual=skip_manual,
        )
    except Exception as exc:
        logger.exception("stage=background_run trigger=%s error=%s", trigger, exc)


def _spawn_background_run(
    container: AppContainer,
    trigger: RunTrigger,
    *,
    force: bool = False,
    skip_manual: bool = False,
) -> bool:
    if is_run_in_progress():
        return False
    thread = threading.Thread(
        target=lambda: _run_pipeline_sync(container, trigger, force=force, skip_manual=skip_manual),
        daemon=True,
        name=f"rss-distill-{trigger}",
    )
    thread.start()
    return True


def create_app(
    container: AppContainer,
    *,
    config_path: Path | None = None,
    close_repo_on_shutdown: bool = True,
    enable_scheduler: bool = True,
    require_auth: bool = True,
) -> FastAPI:
    """Create the FastAPI application wired to the given AppContainer."""
    hasher = container.password_hasher or Argon2PasswordHasher()
    if require_auth:
        cipher = require_secret_cipher(container)
        boot_user, generated_pw = ensure_default_admin(
            container.repository, hasher, container.clock
        )
        if generated_pw is not None:
            cred_path = write_bootstrap_credentials_file(
                container.config.server.db_path, boot_user.email, generated_pw
            )
            logger.warning(
                "BOOTSTRAP_ADMIN_CREATED email=%s credentials_file=%s",
                boot_user.email,
                cred_path,
            )
    else:
        from rss_distill.adapters.crypto_aesgcm import AesGcmSecretCipher, generate_master_key

        cipher = container.secret_cipher or AesGcmSecretCipher(generate_master_key())
    cfg_path = resolve_config_path(config_path)
    state: dict[str, AppContainer] = {"container": container}
    feed_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rss-feed-refresh")

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        cur = state["container"]
        recovered = cur.repository.recover_stale_runs(cur.clock.now())
        if recovered:
            logger.warning("stage=startup recovered_stale_runs=%d", recovered)
        with cur.repository.transaction():
            cur.repository.prune_expired_auth_records(cur.clock.now())
        if enable_scheduler:
            if cur.config.retention.cleanup_interval_hours > 0:
                await asyncio.to_thread(
                    run_retention_cleanup,
                    config=cur.config,
                    clock=cur.clock,
                    repo=cur.repository,
                )
            if should_catch_up(
                cur.repository,
                cur.clock,
                min_active_refresh_interval(cur.config),
                config=cur.config,
            ):
                logger.info("stage=startup action=catch_up_run")
                _spawn_background_run(cur, "startup", skip_manual=True)

            last_cleanup_at = cur.clock.now()

            async def _scheduled_job() -> None:
                nonlocal last_cleanup_at
                active = state["container"]
                await asyncio.to_thread(_run_pipeline_sync, active, "schedule", skip_manual=True)
                interval_h = active.config.retention.cleanup_interval_hours
                if interval_h > 0 and (active.clock.now() - last_cleanup_at) >= timedelta(
                    hours=interval_h
                ):
                    last_cleanup_at = active.clock.now()
                    await asyncio.to_thread(
                        run_retention_cleanup,
                        config=active.config,
                        clock=active.clock,
                        repo=active.repository,
                    )

            cur.scheduler.start(_scheduled_job)
        try:
            yield
        finally:
            if enable_scheduler:
                cur.scheduler.stop()
            feed_executor.shutdown(wait=False)
            if close_repo_on_shutdown:
                state["container"].repository.close()

    app = FastAPI(
        title=container.config.reader.title,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    register_auth(app, state, hasher=hasher, cipher=cipher, require_auth=require_auth)
    refresh_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60)

    def _save_and_reload(updated: AppConfig) -> None:
        cur = state["container"]
        save_config(updated, cfg_path, now=cur.clock.now())
        set_log_level(updated.logging.level)
        state["container"] = rebuild_for_config(cur, updated)

    @app.get("/healthz", response_model=None)
    def healthz(request: Request) -> JSONResponse:
        health = build_health_status(state["container"])
        user = current_user(request)
        if require_auth and (user is None or user.role != "admin"):
            payload: dict[str, Any] = {"status": health.status, "db_ok": health.db_ok}
        else:
            payload = health.model_dump(mode="json")
        return JSONResponse(
            status_code=200 if health.db_ok else 503,
            content=payload,
        )

    def _register_static_asset(
        route_path: str, filename: str, media_type: str, headers: dict[str, str]
    ) -> None:
        asset_path = _STATIC_DIR / filename

        @app.get(route_path, response_model=None)
        def _serve_asset() -> Response:
            if not asset_path.is_file():
                raise HTTPException(status_code=404, detail="Asset not found")
            return Response(
                content=asset_path.read_bytes(),
                media_type=media_type,
                headers=headers,
            )

    for _route_path, (_filename, _media_type, _headers) in _STATIC_ASSETS.items():
        _register_static_asset(_route_path, _filename, _media_type, _headers)

    def _run_feed_task(cur: AppContainer, feed_cfg: FeedConfig, *, force: bool) -> None:
        try:
            refresh_feed(
                feed_cfg,
                config=cur.config,
                clock=cur.clock,
                http=cur.http,
                feed_parser=cur.feed_parser,
                extractor=cur.extractor,
                repo=cur.repository,
                provider_resolver=cur.distill_provider_resolver,
                image_processor=cur.image_processor,
                force=force,
            )
        except Exception as exc:
            logger.exception("stage=feed_refresh feed=%r error=%s", feed_cfg.name, exc)

    def _spawn_feed_refresh(
        cur: AppContainer,
        feed_cfg: FeedConfig,
        *,
        force: bool = True,
    ) -> tuple[int, bool]:
        feed = cur.repository.upsert_feed(feed_cfg.url, feed_cfg.name, feed_cfg.category)
        if is_feed_refreshing(feed.id):
            return feed.id, False
        feed_executor.submit(_run_feed_task, cur, feed_cfg, force=force)
        return feed.id, True

    def _resolve_icon_maps(
        cur: AppContainer,
    ) -> tuple[dict[int, ResolvedIcon], dict[str, ResolvedIcon], dict[str, ResolvedIcon]]:
        feeds = cur.repository.list_feeds()
        feed_cfg_by_url = {f.url: f for f in cur.config.feeds}
        cached_keys = cur.repository.list_cached_icon_keys()
        feed_icons_by_id: dict[int, ResolvedIcon] = {}
        feed_icons_by_url: dict[str, ResolvedIcon] = {}
        for feed in feeds:
            cfg = feed_cfg_by_url.get(feed.url)
            resolved = resolve_feed_icon(feed, cfg.icon if cfg else None, cached_keys)
            feed_icons_by_id[feed.id] = resolved
            feed_icons_by_url[feed.url] = resolved
        for cfg in cur.config.feeds:
            if cfg.url not in feed_icons_by_url:
                feed_icons_by_url[cfg.url] = resolve_feed_icon(None, cfg.icon, cached_keys)
        categories = {f.category for f in cur.config.feeds} | set(cur.config.group_icons.keys())
        group_icons = {
            cat: resolve_group_icon(cur.config.group_icons.get(cat), cached_keys)
            for cat in categories
        }
        return feed_icons_by_id, feed_icons_by_url, group_icons

    def _process_icon_form_submission(
        cur: AppContainer,
        parsed_form: ParsedForm,
        *,
        current_spec: str | None = None,
    ) -> str | None:
        fields = parsed_form.fields
        if fields.get("clear_icon"):
            return None
        uploaded = parsed_form.files.get("icon_file")
        if uploaded is not None and uploaded.data:
            processed = prepare_icon_bytes(
                uploaded.data,
                max_bytes=cur.config.extraction.max_image_bytes,
                image_processor=cur.image_processor,
            )
            if processed is None:
                raise ValueError(
                    "Uploaded icon must be a valid PNG, JPEG, GIF, WebP, AVIF, or ICO image."
                )
            ct, data = processed
            key = icon_upload_key(data)
            cur.repository.save_cached_icon(
                key,
                source_url=None,
                content_type=ct,
                data=data,
                updated_at=cur.clock.now(),
            )
            return key
        raw_icon = fields.get("icon", "").strip()
        if not raw_icon:
            if current_spec and current_spec.startswith("upload:"):
                return current_spec
            return None
        validated = validate_icon_spec(raw_icon)
        classified = classify_icon_spec(validated)
        if classified is not None and classified[0] == "url":
            url = classified[1]
            key = icon_url_key(url)
            if key not in cur.repository.list_cached_icon_keys():
                fetched = fetch_icon_bytes(
                    url,
                    cur.http,
                    max_bytes=cur.config.extraction.max_image_bytes,
                    image_processor=cur.image_processor,
                )
                if fetched is not None:
                    ct, data = fetched
                    cur.repository.save_cached_icon(
                        key,
                        source_url=url,
                        content_type=ct,
                        data=data,
                        updated_at=cur.clock.now(),
                    )
        return validated

    def _serialize_feed_status(
        cur: AppContainer,
        feed: Feed,
        feed_cfg: FeedConfig | None,
        counts_map: dict[int, FeedArticleCounts],
        icon: ResolvedIcon | None = None,
    ) -> dict[str, Any]:
        now = cur.clock.now()
        interval = (
            effective_refresh_interval(feed_cfg, cur.config)
            if feed_cfg is not None
            else cur.config.reader.refresh_interval_minutes
        )
        mode = (
            effective_processing_mode(feed_cfg, cur.config)
            if feed_cfg is not None
            else ("on_demand" if cur.config.reader.on_demand_processing else "distill")
        )
        next_at = planned_next_run_at(feed.last_checked_at, interval, now)
        fc = counts_map.get(feed.id)
        return {
            "id": feed.id,
            "name": feed.name,
            "category": feed.category,
            "article_count": fc.total if fc else 0,
            "unread_count": fc.unread if fc else 0,
            "last_checked_at": feed.last_checked_at.isoformat() if feed.last_checked_at else None,
            "next_run_at": next_at.isoformat() if next_at else None,
            "refresh_interval_minutes": interval,
            "processing_mode": mode,
            "refreshing": is_feed_refreshing(feed.id),
            "consecutive_failures": feed.consecutive_failures,
            "last_error": feed.last_error,
            "icon": (icon or ResolvedIcon()).model_dump(mode="json"),
        }

    @app.post("/refresh", response_model=None)
    async def post_refresh(request: Request) -> RedirectResponse:
        return_to = safe_local_redirect(request.headers.get("referer"), default="/")
        _spawn_background_run(state["container"], "manual", force=True)
        return RedirectResponse(url=return_to, status_code=303)

    @app.get("/", response_model=None)
    def index() -> RedirectResponse:
        return RedirectResponse(url="/articles", status_code=303)

    @app.get("/articles", response_class=HTMLResponse)
    def get_articles(
        request: Request,
        view: str = "all",
        category: str | None = None,
        feed_id: OptionalIntQuery = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
        preset: str = "all",
        show_read: bool = False,
        show_ignored: bool = False,
        sort: str = "oldest",
    ) -> HTMLResponse:
        cur = state["container"]
        uid = current_user_id(request)
        user = current_user(request)
        now = cur.clock.now()
        resolved_from, resolved_to, resolved_preset = _resolve_article_window(
            from_ts, to_ts, preset, now
        )
        resolved_sort = _resolve_sort_order(sort)
        raw_view = view.strip().lower()
        resolved_category = category.strip() if category and category.strip() else None
        if raw_view == "saved":
            resolved_view: ArticlesViewMode = "saved"
            resolved_category = None
        elif raw_view == "feed" or (raw_view == "all" and feed_id is not None):
            resolved_view = "feed"
            resolved_category = None
        elif raw_view == "group" or (raw_view == "all" and resolved_category is not None):
            resolved_view = "group"
            feed_id = None
        else:
            resolved_view = "all"
            resolved_category = None
            feed_id = None
        read_since = (
            now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            if show_read
            else None
        )
        feeds = cur.repository.list_feeds()
        feed_cfg_by_url = {f.url: f for f in cur.config.feeds}
        feed_icons_by_id, _feed_icons_by_url, group_icons = _resolve_icon_maps(cur)
        counts = cur.repository.count_articles_by_feed(
            from_ts=resolved_from,
            to_ts=resolved_to,
            only_unread=not show_read,
            read_since=read_since,
            include_ignored=show_ignored,
            user_id=uid,
        )
        summaries: list[FeedArticleSummary] = []
        for f in feeds:
            fc = counts.get(f.id) or FeedArticleCounts()
            feed_cfg = feed_cfg_by_url.get(f.url)
            interval = (
                effective_refresh_interval(feed_cfg, cur.config)
                if feed_cfg is not None
                else cur.config.reader.refresh_interval_minutes
            )
            mode = (
                effective_processing_mode(feed_cfg, cur.config)
                if feed_cfg is not None
                else ("on_demand" if cur.config.reader.on_demand_processing else "distill")
            )
            summaries.append(
                FeedArticleSummary(
                    feed=f,
                    article_count=fc.total,
                    read_count=fc.read,
                    unread_count=fc.unread,
                    extracted_count=fc.extracted,
                    unextracted_count=fc.unextracted,
                    distilled_count=fc.distilled,
                    undistilled_count=fc.undistilled,
                    refresh_interval_minutes=interval,
                    next_run_at=planned_next_run_at(f.last_checked_at, interval, now),
                    refreshing=is_feed_refreshing(f.id),
                    processing_mode=mode,
                    icon=feed_icons_by_id.get(f.id, ResolvedIcon()),
                )
            )
        total_unread_count = sum(s.unread_count for s in summaries)
        saved_count = cur.repository.count_saved_articles(user_id=uid)
        saved_counts_by_feed = cur.repository.count_saved_articles_by_feed(user_id=uid)
        show_preview, auto_mode, auto_delay, mobile_after, share_action = _effective_reader_prefs(
            cur, uid
        )
        html = cur.renderer.render_articles(
            ArticlesView(
                feed_summaries=summaries,
                feeds_by_id={f.id: f for f in feeds},
                feed_icons=feed_icons_by_id,
                group_icons=group_icons,
                from_ts=resolved_from,
                to_ts=resolved_to,
                feed_id=feed_id,
                view_mode=resolved_view,
                selected_category=resolved_category,
                preset=resolved_preset,
                only_unread=not show_read,
                show_read=show_read,
                show_ignored=show_ignored,
                sort_order=resolved_sort,
                read_since=read_since,
                total_unread_count=total_unread_count,
                saved_count=saved_count,
                saved_counts_by_feed=saved_counts_by_feed,
                show_article_preview=show_preview,
                auto_mark_read_mode=auto_mode,
                auto_mark_read_delay_seconds=auto_delay,
                mobile_after_mark_read=mobile_after,
                share_button_action=share_action,
                config_read_only=(False if uid is not None else not is_config_writable(cfg_path)),
            ),
            header_status=build_header_status(cur, user_id=uid),
            current_user=user,
            csrf_token=current_csrf_token(request),
            csp_nonce=current_csp_nonce(request),
        )
        return HTMLResponse(content=html)

    @app.post("/api/reader/settings", response_model=None)
    async def api_update_reader_settings(request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        if uid is None and not is_config_writable(cfg_path):
            raise HTTPException(
                status_code=403,
                detail="Config file is mounted read-only; settings cannot be saved.",
            )
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            try:
                parsed = await request.json()
            except (ValueError, UnicodeEncodeError) as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=400, detail="Invalid JSON payload")
            body = parsed
        try:
            updated = apply_articles_settings_updates(cur.config, body)
        except (ValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if uid is not None:
            with cur.repository.transaction():
                cur.repository.upsert_user_preferences(
                    uid,
                    show_article_preview=updated.reader.show_article_preview,
                    auto_mark_read_mode=updated.reader.auto_mark_read_mode,
                    auto_mark_read_delay_seconds=updated.reader.auto_mark_read_delay_seconds,
                    mobile_after_mark_read=updated.reader.mobile_after_mark_read,
                    share_button_action=updated.reader.share_button_action,
                    updated_at=cur.clock.now(),
                )
        else:
            _save_and_reload(updated)
        return JSONResponse(
            content={
                "show_article_preview": updated.reader.show_article_preview,
                "auto_mark_read_mode": updated.reader.auto_mark_read_mode,
                "auto_mark_read_delay_seconds": updated.reader.auto_mark_read_delay_seconds,
                "mobile_after_mark_read": updated.reader.mobile_after_mark_read,
                "share_button_action": updated.reader.share_button_action,
            }
        )

    @app.post("/api/feeds/refresh", response_model=None)
    def api_refresh_all_feeds(request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        if not refresh_limiter.allow(f"user:{uid or 'anon'}"):
            raise HTTPException(status_code=429, detail="Too many refresh requests; please wait.")
        started_ids: list[int] = []
        for feed_cfg in cur.config.feeds:
            feed_id, started = _spawn_feed_refresh(cur, feed_cfg, force=True)
            if started:
                started_ids.append(feed_id)
        feeds = cur.repository.list_feeds()
        feed_cfg_by_url = {f.url: f for f in cur.config.feeds}
        feed_icons_by_id, _, _ = _resolve_icon_maps(cur)
        counts_map = cur.repository.count_articles_by_feed(user_id=uid)
        payload = [
            _serialize_feed_status(
                cur,
                f,
                feed_cfg_by_url.get(f.url),
                counts_map,
                icon=feed_icons_by_id.get(f.id),
            )
            for f in feeds
        ]
        return JSONResponse(
            content={
                "started": started_ids,
                "any_refreshing": any(item["refreshing"] for item in payload),
                "feeds": payload,
            }
        )

    @app.post("/api/feeds/{feed_id}/refresh", response_model=None)
    def api_refresh_single_feed(feed_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        if not refresh_limiter.allow(f"user:{uid or 'anon'}"):
            raise HTTPException(status_code=429, detail="Too many refresh requests; please wait.")
        feeds_by_id = {f.id: f for f in cur.repository.list_feeds()}
        feed = feeds_by_id.get(feed_id)
        if feed is None:
            raise HTTPException(status_code=404, detail="Feed not found")
        feed_cfg_by_url = {f.url: f for f in cur.config.feeds}
        feed_cfg = feed_cfg_by_url.get(feed.url)
        if feed_cfg is None:
            raise HTTPException(status_code=404, detail="Feed not configured")
        _, started = _spawn_feed_refresh(cur, feed_cfg, force=True)
        counts_map = cur.repository.count_articles_by_feed(user_id=uid)
        feed_icons_by_id, _, _ = _resolve_icon_maps(cur)
        return JSONResponse(
            content={
                "started": started,
                "feed": _serialize_feed_status(
                    cur,
                    feed,
                    feed_cfg,
                    counts_map,
                    icon=feed_icons_by_id.get(feed.id),
                ),
            }
        )

    @app.get("/api/feeds/status", response_model=None)
    def api_feeds_status(
        request: Request,
        from_ts: str | None = None,
        to_ts: str | None = None,
        show_read: bool = False,
        show_ignored: bool = False,
        read_since: str | None = None,
    ) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        feeds = cur.repository.list_feeds()
        feed_cfg_by_url = {f.url: f for f in cur.config.feeds}
        feed_icons_by_id, _, _ = _resolve_icon_maps(cur)
        counts_map = cur.repository.count_articles_by_feed(
            from_ts=_parse_dt_input(from_ts),
            to_ts=_parse_dt_input(to_ts),
            only_unread=not show_read,
            read_since=_parse_dt_input(read_since),
            include_ignored=show_ignored,
            user_id=uid,
        )
        payload = [
            _serialize_feed_status(
                cur,
                f,
                feed_cfg_by_url.get(f.url),
                counts_map,
                icon=feed_icons_by_id.get(f.id),
            )
            for f in feeds
        ]
        filtered_unread = sum(item["unread_count"] for item in payload)
        saved_counts_by_feed = cur.repository.count_saved_articles_by_feed(user_id=uid)
        return JSONResponse(
            content={
                "any_refreshing": any(item["refreshing"] for item in payload),
                "filtered_unread_count": filtered_unread,
                "total_unread_count": cur.repository.count_unread_articles(user_id=uid),
                "saved_count": cur.repository.count_saved_articles(user_id=uid),
                "saved_counts_by_feed": {
                    str(fid): cnt for fid, cnt in saved_counts_by_feed.items()
                },
                "feeds": payload,
            }
        )

    @app.get("/api/articles", response_model=None)
    def api_list_articles(
        request: Request,
        feed_id: OptionalIntQuery = None,
        category: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
        only_unread: bool = False,
        only_saved: bool = False,
        read_since: str | None = None,
        include_ignored: bool = False,
        sort: str = "oldest",
        limit: int = 50,
        offset: int = 0,
    ) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        safe_limit = max(1, min(limit, 200))
        safe_offset = max(0, offset)
        resolved_sort = _resolve_sort_order(sort)
        feeds = cur.repository.list_feeds()
        feeds_by_id = {f.id: f for f in feeds}
        feed_icons_by_id, _, _ = _resolve_icon_maps(cur)
        if only_saved:
            rows = cur.repository.list_articles_in_range(
                feed_id=feed_id,
                only_saved=True,
                include_ignored=True,
                sort_order=resolved_sort,
                limit=safe_limit + 1,
                offset=safe_offset,
                user_id=uid,
            )
        else:
            cat_filter = category.strip() if category and category.strip() else None
            feed_ids = (
                [f.id for f in feeds if f.category == cat_filter]
                if feed_id is None and cat_filter is not None
                else None
            )
            rows = cur.repository.list_articles_in_range(
                from_ts=_parse_dt_input(from_ts),
                to_ts=_parse_dt_input(to_ts),
                feed_id=feed_id,
                feed_ids=feed_ids,
                only_unread=only_unread,
                read_since=_parse_dt_input(read_since),
                include_ignored=include_ignored,
                sort_order=resolved_sort,
                limit=safe_limit + 1,
                offset=safe_offset,
                user_id=uid,
            )
        has_more = len(rows) > safe_limit
        page_rows = rows[:safe_limit]
        image_counts = cur.repository.count_article_images_bulk([a.id for a in page_rows])
        show_preview, _, _, _, _ = _effective_reader_prefs(cur, uid)
        items = [
            {
                "id": a.id,
                "uuid": a.uuid,
                "feed_id": a.feed_id,
                "feed_name": feeds_by_id[a.feed_id].name if a.feed_id in feeds_by_id else None,
                "feed_category": (
                    feeds_by_id[a.feed_id].category if a.feed_id in feeds_by_id else None
                ),
                "feed_icon": feed_icons_by_id.get(a.feed_id, ResolvedIcon()).model_dump(
                    mode="json"
                ),
                "title": a.title,
                "excerpt": _build_article_excerpt(
                    a,
                    enabled=show_preview,
                ),
                "canonical_url": a.canonical_url,
                "published_at": a.published_at.isoformat() if a.published_at else None,
                "discovered_at": a.discovered_at.isoformat(),
                "read_at": a.read_at.isoformat() if a.read_at else None,
                "is_read": a.read_at is not None,
                "saved_at": a.saved_at.isoformat() if a.saved_at else None,
                "is_saved": a.saved_at is not None,
                "status": a.status,
                "image_url": a.image_url,
                "has_image": a.has_image,
                "image_count": image_counts.get(a.id, 0),
                "has_extracted": a.extracted_text is not None,
                "has_distilled": a.distilled_text is not None,
            }
            for a in page_rows
        ]
        return JSONResponse(content={"articles": items, "has_more": has_more})

    def _serialize_article_payload(art: Article, config: AppConfig) -> dict[str, Any]:
        payload = art.model_dump(mode="json")
        cost_usd: float | None = None
        if art.distill_model and art.distill_model in config.llm.pricing_per_million:
            pricing = config.llm.pricing_per_million[art.distill_model]
            cost_usd = (
                art.distill_input_tokens * pricing.input
                + art.distill_output_tokens * pricing.output
            ) / 1_000_000
        payload["distill_cost_usd"] = cost_usd
        images_meta = state["container"].repository.list_article_images_meta(art.id)
        payload["images"] = [
            {
                "id": img.id,
                "position": img.position,
                "alt_text": img.alt_text,
                "width": img.width,
                "height": img.height,
                "url": f"/api/articles/{art.id}/images/{img.id}",
            }
            for img in images_meta
        ]
        return payload

    @app.post("/api/articles/mark-read", response_model=None)
    async def api_mark_articles_read(request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            try:
                parsed = await request.json()
            except (ValueError, UnicodeEncodeError) as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
            if isinstance(parsed, dict):
                body = parsed
        raw_feed_id = body.get("feed_id")
        feed_id = int(raw_feed_id) if raw_feed_id is not None else None
        raw_category = body.get("category")
        cat_filter = (
            raw_category.strip() if isinstance(raw_category, str) and raw_category.strip() else None
        )
        feed_ids = (
            [f.id for f in cur.repository.list_feeds() if f.category == cat_filter]
            if feed_id is None and cat_filter is not None
            else None
        )
        from_dt = _parse_dt_input(body.get("from_ts"))
        to_dt = _parse_dt_input(body.get("to_ts"))
        include_ignored = bool(body.get("include_ignored", False))
        with cur.repository.transaction():
            updated = cur.repository.mark_articles_read(
                cur.clock.now(),
                feed_id=feed_id,
                feed_ids=feed_ids,
                from_ts=from_dt,
                to_ts=to_dt,
                user_id=uid,
            )
        counts = cur.repository.count_articles_by_feed(
            from_ts=from_dt, to_ts=to_dt, include_ignored=include_ignored, user_id=uid
        )
        filtered_unread = sum(c.unread for c in counts.values())
        feed_unread = counts[feed_id].unread if feed_id is not None and feed_id in counts else 0
        return JSONResponse(
            content={
                "updated": updated,
                "feed_unread_count": feed_unread if feed_id is not None else None,
                "feed_unread_counts": {str(fid): c.unread for fid, c in counts.items()},
                "filtered_unread_count": filtered_unread,
                "total_unread_count": cur.repository.count_unread_articles(user_id=uid),
            }
        )

    @app.post("/api/articles/{article_id}/read", response_model=None)
    async def api_set_article_read(article_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            try:
                parsed = await request.json()
            except (ValueError, UnicodeEncodeError) as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
            if isinstance(parsed, dict):
                body = parsed
        mark_read = bool(body.get("read", True))
        from_dt = _parse_dt_input(body.get("from_ts"))
        to_dt = _parse_dt_input(body.get("to_ts"))
        include_ignored = bool(body.get("include_ignored", False))
        with cur.repository.transaction():
            art = cur.repository.set_article_read(
                article_id,
                cur.clock.now() if mark_read else None,
                user_id=uid,
            )
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        counts = cur.repository.count_articles_by_feed(
            from_ts=from_dt, to_ts=to_dt, include_ignored=include_ignored, user_id=uid
        )
        filtered_unread = sum(c.unread for c in counts.values())
        feed_unread = counts[art.feed_id].unread if art.feed_id in counts else 0
        return JSONResponse(
            content={
                "article": _serialize_article_payload(art, cur.config),
                "feed_unread_count": feed_unread,
                "filtered_unread_count": filtered_unread,
                "total_unread_count": cur.repository.count_unread_articles(user_id=uid),
            }
        )

    @app.get("/api/articles/{article_id}", response_model=None)
    def api_get_article(article_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        art = cur.repository.get_article(article_id, user_id=current_user_id(request))
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        return JSONResponse(content=_serialize_article_payload(art, cur.config))

    @app.post("/api/articles/{article_id}/extract", response_model=None)
    async def api_extract_article(article_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        art = await asyncio.to_thread(
            extract_single_article,
            article_id,
            config=cur.config,
            http=cur.http,
            extractor=cur.extractor,
            repo=cur.repository,
            image_processor=cur.image_processor,
        )
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        if uid is not None:
            art = cur.repository.get_article(art.id, user_id=uid) or art
        return JSONResponse(content=_serialize_article_payload(art, cur.config))

    @app.post("/api/articles/{article_id}/distill", response_model=None)
    async def api_distill_article(
        article_id: int,
        request: Request,
        force: bool = False,
    ) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        should_force = bool(force)
        if not should_force:
            raw = await request.body()
            if raw.strip():
                try:
                    parsed = await request.json()
                except (ValueError, UnicodeEncodeError) as exc:
                    raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
                if isinstance(parsed, dict):
                    should_force = bool(parsed.get("force", False))
        art = await asyncio.to_thread(
            extract_and_distill_article,
            article_id,
            config=cur.config,
            clock=cur.clock,
            http=cur.http,
            extractor=cur.extractor,
            repo=cur.repository,
            provider_resolver=cur.distill_provider_resolver,
            image_processor=cur.image_processor,
            force=should_force,
        )
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        if uid is not None:
            art = cur.repository.get_article(art.id, user_id=uid) or art
        return JSONResponse(content=_serialize_article_payload(art, cur.config))

    @app.post("/api/articles/{article_id}/save", response_model=None)
    async def api_save_article(article_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        uid = current_user_id(request)
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            try:
                parsed = await request.json()
            except (ValueError, UnicodeEncodeError) as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
            if isinstance(parsed, dict):
                body = parsed
        mark_saved = bool(body.get("saved", True))
        warning: str | None = None
        if mark_saved:
            art, warning = await asyncio.to_thread(
                save_article_for_later,
                article_id,
                config=cur.config,
                clock=cur.clock,
                http=cur.http,
                extractor=cur.extractor,
                repo=cur.repository,
                provider_resolver=cur.distill_provider_resolver,
                image_processor=cur.image_processor,
                user_id=uid,
            )
        else:
            with cur.repository.transaction():
                art = cur.repository.set_article_saved(article_id, None, user_id=uid)
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        saved_counts_by_feed = cur.repository.count_saved_articles_by_feed(user_id=uid)
        return JSONResponse(
            content={
                "article": _serialize_article_payload(art, cur.config),
                "saved_count": cur.repository.count_saved_articles(user_id=uid),
                "saved_counts_by_feed": {
                    str(fid): cnt for fid, cnt in saved_counts_by_feed.items()
                },
                "warning": warning,
            }
        )

    @app.get("/api/articles/{article_id}/image", response_model=None)
    def api_get_article_image(article_id: int) -> Response:
        cur = state["container"]
        image = cur.repository.get_article_image(article_id)
        if image is None:
            raise HTTPException(status_code=404, detail="Article image not found")
        return Response(
            content=image.data,
            media_type=image.content_type,
            headers={
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/articles/{article_id}/images/{image_id}", response_model=None)
    def api_get_article_image_by_id(article_id: int, image_id: int) -> Response:
        cur = state["container"]
        image = cur.repository.get_article_image_by_id(article_id, image_id)
        if image is None:
            raise HTTPException(status_code=404, detail="Article image not found")
        return Response(
            content=image.data,
            media_type=image.content_type,
            headers={
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/icons/{icon_key}", response_model=None)
    def api_get_cached_icon(icon_key: str) -> Response:
        if not ICON_KEY_RE.fullmatch(icon_key):
            raise HTTPException(status_code=404, detail="Icon not found")
        cur = state["container"]
        icon = cur.repository.get_cached_icon(icon_key)
        if icon is None:
            raise HTTPException(status_code=404, detail="Icon not found")
        return Response(
            content=icon.data,
            media_type=icon.content_type,
            headers={
                "Cache-Control": "private, max-age=86400, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/issues", response_class=HTMLResponse)
    def list_issues(request: Request) -> HTMLResponse:
        cur = state["container"]
        uid = current_user_id(request)
        issues = cur.repository.list_issues()[: cur.config.reader.max_issues_retained]
        view = cur.repository.get_issue(issues[0].id) if issues else None
        html = cur.renderer.render_issue(
            view,
            issues=issues,
            max_issues_retained=cur.config.reader.max_issues_retained,
            header_status=build_header_status(cur, user_id=uid),
            current_user=current_user(request),
            csrf_token=current_csrf_token(request),
            csp_nonce=current_csp_nonce(request),
        )
        return HTMLResponse(content=html)

    @app.get("/issues/{issue_id}", response_class=HTMLResponse)
    def get_issue(issue_id: int, request: Request) -> HTMLResponse:
        cur = state["container"]
        uid = current_user_id(request)
        view = cur.repository.get_issue(issue_id)
        if view is None:
            raise HTTPException(status_code=404, detail="Issue not found")
        if view.issue.opened_at is None:
            cur.repository.mark_issue_opened(issue_id, cur.clock.now())
            view = cur.repository.get_issue(issue_id) or view
        issues = cur.repository.list_issues()[: cur.config.reader.max_issues_retained]
        html = cur.renderer.render_issue(
            view,
            issues=issues,
            max_issues_retained=cur.config.reader.max_issues_retained,
            header_status=build_header_status(cur, user_id=uid),
            current_user=current_user(request),
            csrf_token=current_csrf_token(request),
            csp_nonce=current_csp_nonce(request),
        )
        return HTMLResponse(content=html)

    @app.get("/diagnostics", response_class=HTMLResponse)
    def get_diagnostics(level: str = "ALL", q: str = "") -> RedirectResponse:
        query_params: dict[str, str] = {"section": "diagnostics"}
        if level and level.upper() != "ALL":
            query_params["level"] = level
        if q:
            query_params["q"] = q
        return RedirectResponse(url=f"/settings?{urlencode(query_params)}", status_code=303)

    @app.get("/diagnostics/logs.txt", response_class=PlainTextResponse)
    def download_logs(level: str = "ALL", q: str = "") -> PlainTextResponse:
        return PlainTextResponse(
            content=format_logs_text(level=level, search=q, limit=500),
            headers={"Content-Disposition": 'attachment; filename="rss_distill.log.txt"'},
        )

    def _render_settings_page(
        cur: AppContainer,
        *,
        section: str = "feeds",
        message: str | None = None,
        error: str | None = None,
        status_code: int = 200,
        diag_level: str = "ALL",
        diag_query: str = "",
        request: Request | None = None,
    ) -> HTMLResponse:
        user = current_user(request) if request is not None else None
        sess = current_session(request) if request is not None else None
        uid = user.id if user is not None else None
        if user is not None and user.role == "user":
            effective_section = section if section in {"appearance", "security"} else "appearance"
        else:
            effective_section = section
        sec = get_section(effective_section)
        _, feed_icons_by_url, group_icons = _resolve_icon_maps(cur)
        sec_ctx = (
            build_security_context(cur, user, sess, cipher)
            if sec.id == "security" and user is not None
            else {}
        )
        usr_ctx = (
            build_users_context(cur)
            if sec.id == "users" and (user is None or user.role == "admin")
            else {}
        )
        diag_ctx = (
            {
                "view": build_diagnostics_view(cur, level=diag_level, query=diag_query),
                "level_filter": diag_level.upper(),
                "query": diag_query,
            }
            if sec.id == "diagnostics" and (user is None or user.role == "admin")
            else {}
        )
        html = cur.renderer.render_settings(
            cur.config,
            section=sec.id,
            sections=sections_for_role(user.role if user is not None else None),
            message=message,
            error=error,
            backups=_list_backups(cfg_path),
            read_only=not is_config_writable(cfg_path),
            header_status=build_header_status(cur, user_id=uid),
            feed_icons=feed_icons_by_url,
            group_icons=group_icons,
            current_user=user,
            security_ctx=sec_ctx,
            users_ctx=usr_ctx,
            diagnostics_ctx=diag_ctx,
            csrf_token=current_csrf_token(request) if request is not None else "",
            csp_nonce=current_csp_nonce(request) if request is not None else "",
        )
        return HTMLResponse(content=html, status_code=status_code)

    @app.get("/settings", response_class=HTMLResponse)
    def get_settings(
        request: Request,
        section: str = "feeds",
        msg: str | None = None,
        err: str | None = None,
        level: str = "ALL",
        q: str = "",
    ) -> HTMLResponse:
        return _render_settings_page(
            state["container"],
            section=section,
            message=msg,
            error=err,
            diag_level=level,
            diag_query=q,
            request=request,
        )

    @app.post("/settings/feeds/add", response_model=None)
    async def add_feed(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            parsed_form = await _read_parsed_form(request)
            form = parsed_form.fields
            icon_spec = _process_icon_form_submission(cur, parsed_form)
            new_feed = FeedConfig(
                name=form.get("name", "").strip(),
                url=form.get("url", "").strip(),
                category=form.get("category", "General").strip() or "General",
                icon=icon_spec,
                full_content_in_rss=bool(form.get("full_content_in_rss")),
                refresh_interval_minutes=_parse_optional_int(form.get("refresh_interval_minutes")),
                processing_mode=_parse_optional_processing_mode(form.get("processing_mode")),
                max_age_hours=_parse_optional_int(form.get("max_age_hours")),
                bootstrap_items=_parse_optional_int(form.get("bootstrap_items")),
                blocked_keywords=[
                    line.strip()
                    for line in form.get("blocked_keywords", "").splitlines()
                    if line.strip()
                ],
                blocked_regex=[
                    line.strip()
                    for line in form.get("blocked_regex", "").splitlines()
                    if line.strip()
                ],
                distill_provider=form.get("distill_provider", "").strip() or None,
                distill_model=form.get("distill_model", "").strip() or None,
                distill_prompt=form.get("distill_prompt", "").strip() or None,
            )
            updated = AppConfig.model_validate(
                {
                    **cur.config.model_dump(),
                    "feeds": [*cur.config.model_dump()["feeds"], new_feed.model_dump()],
                }
            )
            updated = _sync_ingest_job_interval(updated)
        except (ValidationError, ValueError, UnicodeEncodeError) as exc:
            return _render_settings_page(
                cur, section="feeds", error=str(exc), status_code=400, request=request
            )
        _save_and_reload(updated)
        return RedirectResponse(url="/settings?section=feeds&msg=Feed+added", status_code=303)

    @app.post("/settings/feeds/update", response_model=None)
    async def update_feed(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            parsed_form = await _read_parsed_form(request)
            form = parsed_form.fields
            orig_url = form.get("original_url", "").strip()
            new_feeds: list[dict[str, Any]] = []
            for feed in cur.config.feeds:
                if feed.url == orig_url:
                    icon_spec = _process_icon_form_submission(
                        cur, parsed_form, current_spec=feed.icon
                    )
                    updated_feed = FeedConfig(
                        name=form.get("name", feed.name).strip() or feed.name,
                        url=feed.url,
                        category=form.get("category", feed.category).strip() or "General",
                        icon=icon_spec,
                        full_content_in_rss=bool(form.get("full_content_in_rss")),
                        refresh_interval_minutes=_parse_optional_int(
                            form.get("refresh_interval_minutes")
                        ),
                        processing_mode=_parse_optional_processing_mode(
                            form.get("processing_mode")
                        ),
                        max_age_hours=_parse_optional_int(form.get("max_age_hours")),
                        bootstrap_items=_parse_optional_int(form.get("bootstrap_items")),
                        blocked_keywords=[
                            line.strip()
                            for line in form.get("blocked_keywords", "").splitlines()
                            if line.strip()
                        ],
                        blocked_regex=[
                            line.strip()
                            for line in form.get("blocked_regex", "").splitlines()
                            if line.strip()
                        ],
                        distill_provider=form.get("distill_provider", "").strip() or None,
                        distill_model=form.get("distill_model", "").strip() or None,
                        distill_prompt=form.get("distill_prompt", "").strip() or None,
                    )
                    new_feeds.append(updated_feed.model_dump())
                else:
                    new_feeds.append(feed.model_dump())
            updated = AppConfig.model_validate({**cur.config.model_dump(), "feeds": new_feeds})
            updated = _sync_ingest_job_interval(updated)
        except (ValidationError, ValueError, UnicodeEncodeError) as exc:
            return _render_settings_page(
                cur, section="feeds", error=str(exc), status_code=400, request=request
            )
        _save_and_reload(updated)
        return RedirectResponse(url="/settings?section=feeds&msg=Feed+updated", status_code=303)

    @app.post("/settings/groups/icon", response_model=None)
    async def update_group_icon(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            parsed_form = await _read_parsed_form(request)
            category = parsed_form.fields.get("category", "").strip()
            if not category:
                raise ValueError("Group category is required")
            group_icons_cfg = dict(cur.config.group_icons)
            icon_spec = _process_icon_form_submission(
                cur, parsed_form, current_spec=group_icons_cfg.get(category)
            )
            if icon_spec is None:
                group_icons_cfg.pop(category, None)
            else:
                group_icons_cfg[category] = icon_spec
            updated = AppConfig.model_validate(
                {**cur.config.model_dump(), "group_icons": group_icons_cfg}
            )
        except (ValidationError, ValueError, UnicodeEncodeError) as exc:
            return _render_settings_page(
                cur, section="feeds", error=str(exc), status_code=400, request=request
            )
        _save_and_reload(updated)
        msg = quote(f"Group icon updated for {category}")
        return RedirectResponse(url=f"/settings?section=feeds&msg={msg}", status_code=303)

    @app.post("/settings/feeds/delete", response_model=None)
    async def delete_feed(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            form = await _read_form(request)
        except (ValueError, UnicodeEncodeError) as exc:
            return _render_settings_page(
                cur, section="feeds", error=str(exc), status_code=400, request=request
            )
        url = form.get("url", "")
        remaining = [f for f in cur.config.feeds if f.url != url]
        updated = _sync_ingest_job_interval(cur.config.model_copy(update={"feeds": remaining}))
        _save_and_reload(updated)
        return RedirectResponse(url="/settings?section=feeds&msg=Feed+removed", status_code=303)

    @app.post("/settings/update", response_model=None)
    async def update_settings(request: Request) -> RedirectResponse | HTMLResponse:
        cur = state["container"]
        try:
            form = await _read_form(request)
        except (ValueError, UnicodeEncodeError) as exc:
            return _render_settings_page(
                cur, section="reader", error=str(exc), status_code=400, request=request
            )
        section_id = form.get("section")
        sec = get_section(section_id or "reader")
        try:
            updated = apply_form_updates(cur.config, form, section_id=section_id)
            if sec.id == "reader":
                updated = _sync_ingest_job_interval(updated)
        except (ValidationError, ValueError) as exc:
            return _render_settings_page(
                cur, section=sec.id, error=str(exc), status_code=400, request=request
            )
        _save_and_reload(updated)
        return RedirectResponse(
            url=f"/settings?section={sec.id}&msg=Settings+saved", status_code=303
        )

    @app.post("/settings/backups/restore", response_model=None)
    async def restore_backup(request: Request) -> RedirectResponse:
        try:
            form = await _read_form(request)
        except (ValueError, UnicodeEncodeError):
            return RedirectResponse(
                url="/settings?section=backups&err=Invalid+backup+request", status_code=303
            )
        raw_name = form.get("filename", "").strip()
        if not _BACKUP_NAME_RE.fullmatch(raw_name):
            return RedirectResponse(
                url="/settings?section=backups&err=Backup+not+found", status_code=303
            )
        history_dir = (cfg_path.parent / "history").resolve()
        backup_file = (history_dir / raw_name).resolve()
        if not backup_file.is_relative_to(history_dir) or not backup_file.is_file():
            return RedirectResponse(
                url="/settings?section=backups&err=Backup+not+found", status_code=303
            )
        try:
            restored = load_config(backup_file)
        except (ValidationError, ValueError) as exc:
            err = quote(f"Could not restore backup: {exc}")
            return RedirectResponse(url=f"/settings?section=backups&err={err}", status_code=303)
        _save_and_reload(restored)
        return RedirectResponse(
            url="/settings?section=backups&msg=Backup+restored", status_code=303
        )

    @app.post("/settings/keywords/add", response_model=None)
    async def add_keyword(request: Request) -> RedirectResponse:
        try:
            form = await _read_form(request)
        except (ValueError, UnicodeEncodeError):
            return RedirectResponse(url="/settings?section=rules", status_code=303)
        keyword = form.get("keyword", "").strip()
        return_to = safe_local_redirect(form.get("return_to"), default="/settings?section=rules")
        cur = state["container"]
        if keyword:
            filters_dict = cur.config.filters.model_dump()
            existing = list(filters_dict["blocked_regex"])
            if keyword.lower() not in {k.lower() for k in existing}:
                existing.append(keyword)
            filters_dict["blocked_regex"] = existing
            updated = AppConfig.model_validate({**cur.config.model_dump(), "filters": filters_dict})
            _save_and_reload(updated)
        return RedirectResponse(url=return_to, status_code=303)

    return app
