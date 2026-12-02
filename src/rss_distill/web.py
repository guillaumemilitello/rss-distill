"""FastAPI web routes, lifespan, auth, diagnostics, and registry-driven UI."""

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from pydantic import ValidationError

from rss_distill.config import (
    AppConfig,
    FeedConfig,
    is_config_writable,
    load_config,
    resolve_config_path,
    save_config,
)
from rss_distill.container import AppContainer, rebuild_for_config
from rss_distill.domain import (
    Article,
    ArticleSortOrder,
    ArticlesView,
    FeedArticleSummary,
    RunTrigger,
    StageStat,
)
from rss_distill.logging_config import format_logs_text, set_log_level
from rss_distill.pipeline import (
    acquire_run_lock,
    extract_and_compress_article,
    extract_single_article,
    is_run_in_progress,
    release_run_lock,
    run_once,
    run_retention_cleanup,
    save_article_for_later,
    should_catch_up,
)
from rss_distill.settings_schema import SETTINGS_SECTIONS, apply_form_updates, get_section
from rss_distill.steps import PipelineStep, get_step, inspect_all_steps
from rss_distill.web_security import (
    SESSION_COOKIE_NAME,
    build_diagnostics_view,
    build_header_status,
    build_health_status,
    extract_request_token,
    tokens_match,
    validate_server_security,
)

logger = logging.getLogger(__name__)


def _list_backups(config_path: Path) -> list[str]:
    history_dir = config_path.parent / "history"
    if not history_dir.exists():
        return []
    return [f.name for f in sorted(history_dir.glob("config.*.yaml"), reverse=True)[:20]]


async def _read_form(request: Request) -> dict[str, str]:
    raw_body = (await request.body()).decode("utf-8", errors="replace")
    parsed = parse_qs(raw_body, keep_blank_values=True)
    return {k: v[0] for k, v in parsed.items() if v}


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


def _run_pipeline_sync(container: AppContainer, trigger: RunTrigger) -> None:
    try:
        run_once(
            config=container.config,
            clock=container.clock,
            http=container.http,
            feed_parser=container.feed_parser,
            extractor=container.extractor,
            deduplicator=container.deduplicator,
            compressor=container.compressor,
            repo=container.repository,
            provider_resolver=container.compress_provider_resolver,
            image_processor=container.image_processor,
            trigger=trigger,
        )
    except Exception as exc:
        logger.exception("stage=background_run trigger=%s error=%s", trigger, exc)


def _spawn_background_run(container: AppContainer, trigger: RunTrigger) -> bool:
    if is_run_in_progress():
        return False
    thread = threading.Thread(
        target=_run_pipeline_sync,
        args=(container, trigger),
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
) -> FastAPI:
    """Create the FastAPI application wired to the given AppContainer."""
    expected_token = validate_server_security(container.config.server.host)
    cfg_path = resolve_config_path(config_path)
    state: dict[str, AppContainer] = {"container": container}
    stage_overrides: dict[str, StageStat] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        cur = state["container"]
        recovered = cur.repository.recover_stale_runs(cur.clock.now())
        if recovered:
            logger.warning("stage=startup recovered_stale_runs=%d", recovered)
        if enable_scheduler:
            if cur.config.retention.cleanup_interval_hours > 0:
                await asyncio.to_thread(
                    run_retention_cleanup,
                    config=cur.config,
                    clock=cur.clock,
                    repo=cur.repository,
                )
            if should_catch_up(
                cur.repository, cur.clock, cur.config.reader.refresh_interval_minutes
            ):
                logger.info("stage=startup action=catch_up_run")
                _spawn_background_run(cur, "startup")

            last_cleanup_at = cur.clock.now()

            async def _scheduled_job() -> None:
                nonlocal last_cleanup_at
                active = state["container"]
                await asyncio.to_thread(_run_pipeline_sync, active, "schedule")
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
            if close_repo_on_shutdown:
                state["container"].repository.close()

    app = FastAPI(title=container.config.reader.title, lifespan=lifespan)

    if expected_token is not None:

        @app.middleware("http")
        async def _token_auth_middleware(request: Request, call_next: Any) -> Any:
            if request.url.path in {"/healthz", "/login"}:
                return await call_next(request)
            if tokens_match(extract_request_token(request), expected_token):
                return await call_next(request)
            accept = request.headers.get("accept", "")
            if request.method == "GET" and "text/html" in accept:
                return RedirectResponse(url="/login", status_code=303)
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

    def _save_and_reload(updated: AppConfig) -> None:
        cur = state["container"]
        save_config(updated, cfg_path, now=cur.clock.now())
        set_log_level(updated.logging.level)
        state["container"] = rebuild_for_config(cur, updated)

    @app.get("/login", response_class=HTMLResponse)
    def get_login() -> HTMLResponse:
        return HTMLResponse(content=state["container"].renderer.render_login())

    @app.post("/login", response_model=None)
    async def post_login(request: Request) -> RedirectResponse | HTMLResponse:
        form = await _read_form(request)
        if expected_token is None or tokens_match(form.get("token"), expected_token):
            resp = RedirectResponse(url="/", status_code=303)
            if expected_token is not None:
                resp.set_cookie(
                    SESSION_COOKIE_NAME,
                    expected_token,
                    httponly=True,
                    samesite="lax",
                )
            return resp
        html = state["container"].renderer.render_login(error="Invalid access token.")
        return HTMLResponse(content=html, status_code=401)

    @app.get("/healthz", response_model=None)
    def healthz() -> JSONResponse:
        health = build_health_status(state["container"])
        return JSONResponse(
            status_code=200 if health.db_ok else 503,
            content=health.model_dump(mode="json"),
        )

    @app.post("/refresh", response_model=None)
    async def post_refresh(request: Request) -> RedirectResponse:
        referer = request.headers.get("referer", "/")
        return_to = "/" if "://" in referer or not referer.startswith("/") else referer
        _spawn_background_run(state["container"], "manual")
        return RedirectResponse(url=return_to, status_code=303)

    @app.get("/", response_model=None)
    def index() -> RedirectResponse:
        return RedirectResponse(url="/articles", status_code=303)

    @app.get("/articles", response_class=HTMLResponse)
    def get_articles(
        from_ts: str | None = None,
        to_ts: str | None = None,
        preset: str = "all",
        show_read: bool = False,
        show_ignored: bool = False,
        sort: str = "oldest",
    ) -> HTMLResponse:
        cur = state["container"]
        resolved_from, resolved_to, resolved_preset = _resolve_article_window(
            from_ts, to_ts, preset, cur.clock.now()
        )
        resolved_sort = _resolve_sort_order(sort)
        read_since = (
            cur.clock.now().astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            if show_read
            else None
        )
        feeds = cur.repository.list_feeds()
        counts = cur.repository.count_articles_by_feed(
            from_ts=resolved_from,
            to_ts=resolved_to,
            only_unread=not show_read,
            read_since=read_since,
            include_ignored=show_ignored,
        )
        summaries: list[FeedArticleSummary] = []
        for f in feeds:
            fc = counts.get(f.id)
            if fc is None or fc.total == 0:
                continue
            summaries.append(
                FeedArticleSummary(
                    feed=f,
                    article_count=fc.total,
                    read_count=fc.read,
                    unread_count=fc.unread,
                    extracted_count=fc.extracted,
                    unextracted_count=fc.unextracted,
                    compressed_count=fc.compressed,
                    uncompressed_count=fc.uncompressed,
                )
            )
        total_unread_count = sum(s.unread_count for s in summaries)
        saved_count = cur.repository.count_saved_articles()
        html = cur.renderer.render_articles(
            ArticlesView(
                feed_summaries=summaries,
                feeds_by_id={f.id: f for f in feeds},
                from_ts=resolved_from,
                to_ts=resolved_to,
                preset=resolved_preset,
                only_unread=not show_read,
                show_read=show_read,
                show_ignored=show_ignored,
                sort_order=resolved_sort,
                read_since=read_since,
                total_unread_count=total_unread_count,
                saved_count=saved_count,
            ),
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.get("/api/articles", response_model=None)
    def api_list_articles(
        feed_id: int | None = None,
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
        safe_limit = max(1, min(limit, 200))
        safe_offset = max(0, offset)
        resolved_sort = _resolve_sort_order(sort)
        if only_saved:
            rows = cur.repository.list_articles_in_range(
                only_saved=True,
                include_ignored=True,
                sort_order=resolved_sort,
                limit=safe_limit + 1,
                offset=safe_offset,
            )
        else:
            rows = cur.repository.list_articles_in_range(
                from_ts=_parse_dt_input(from_ts),
                to_ts=_parse_dt_input(to_ts),
                feed_id=feed_id,
                only_unread=only_unread,
                read_since=_parse_dt_input(read_since),
                include_ignored=include_ignored,
                sort_order=resolved_sort,
                limit=safe_limit + 1,
                offset=safe_offset,
            )
        feeds_by_id = {f.id: f for f in cur.repository.list_feeds()}
        has_more = len(rows) > safe_limit
        items = [
            {
                "id": a.id,
                "uuid": a.uuid,
                "feed_id": a.feed_id,
                "feed_name": feeds_by_id[a.feed_id].name if a.feed_id in feeds_by_id else None,
                "feed_category": (
                    feeds_by_id[a.feed_id].category if a.feed_id in feeds_by_id else None
                ),
                "title": a.title,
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
                "has_extracted": a.extracted_text is not None,
                "has_compressed": a.compressed_text is not None,
            }
            for a in rows[:safe_limit]
        ]
        return JSONResponse(content={"articles": items, "has_more": has_more})

    def _serialize_article_payload(art: Article, config: AppConfig) -> dict[str, Any]:
        payload = art.model_dump(mode="json")
        cost_usd: float | None = None
        if art.compression_model and art.compression_model in config.llm.pricing_per_million:
            pricing = config.llm.pricing_per_million[art.compression_model]
            cost_usd = (
                art.compression_input_tokens * pricing.input
                + art.compression_output_tokens * pricing.output
            ) / 1_000_000
        payload["compression_cost_usd"] = cost_usd
        return payload

    @app.post("/api/articles/mark-read", response_model=None)
    async def api_mark_articles_read(request: Request) -> JSONResponse:
        cur = state["container"]
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        raw_feed_id = body.get("feed_id")
        feed_id = int(raw_feed_id) if raw_feed_id is not None else None
        from_dt = _parse_dt_input(body.get("from_ts"))
        to_dt = _parse_dt_input(body.get("to_ts"))
        include_ignored = bool(body.get("include_ignored", False))
        with cur.repository.transaction():
            updated = cur.repository.mark_articles_read(
                cur.clock.now(),
                feed_id=feed_id,
                from_ts=from_dt,
                to_ts=to_dt,
            )
        counts = cur.repository.count_articles_by_feed(
            from_ts=from_dt, to_ts=to_dt, include_ignored=include_ignored
        )
        filtered_unread = sum(c.unread for c in counts.values())
        feed_unread = counts[feed_id].unread if feed_id is not None and feed_id in counts else 0
        return JSONResponse(
            content={
                "updated": updated,
                "feed_unread_count": feed_unread if feed_id is not None else None,
                "filtered_unread_count": filtered_unread,
                "total_unread_count": cur.repository.count_unread_articles(),
            }
        )

    @app.post("/api/articles/{article_id}/read", response_model=None)
    async def api_set_article_read(article_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            parsed = await request.json()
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
            )
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        counts = cur.repository.count_articles_by_feed(
            from_ts=from_dt, to_ts=to_dt, include_ignored=include_ignored
        )
        filtered_unread = sum(c.unread for c in counts.values())
        feed_unread = counts[art.feed_id].unread if art.feed_id in counts else 0
        return JSONResponse(
            content={
                "article": _serialize_article_payload(art, cur.config),
                "feed_unread_count": feed_unread,
                "filtered_unread_count": filtered_unread,
                "total_unread_count": cur.repository.count_unread_articles(),
            }
        )

    @app.get("/api/articles/{article_id}", response_model=None)
    def api_get_article(article_id: int) -> JSONResponse:
        cur = state["container"]
        art = cur.repository.get_article(article_id)
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        return JSONResponse(content=_serialize_article_payload(art, cur.config))

    @app.post("/api/articles/{article_id}/extract", response_model=None)
    async def api_extract_article(article_id: int) -> JSONResponse:
        cur = state["container"]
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
        return JSONResponse(content=_serialize_article_payload(art, cur.config))

    @app.post("/api/articles/{article_id}/compress", response_model=None)
    async def api_compress_article(article_id: int) -> JSONResponse:
        cur = state["container"]
        art = await asyncio.to_thread(
            extract_and_compress_article,
            article_id,
            config=cur.config,
            clock=cur.clock,
            http=cur.http,
            extractor=cur.extractor,
            repo=cur.repository,
            provider_resolver=cur.compress_provider_resolver,
            image_processor=cur.image_processor,
        )
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        return JSONResponse(content=_serialize_article_payload(art, cur.config))

    @app.post("/api/articles/{article_id}/save", response_model=None)
    async def api_save_article(article_id: int, request: Request) -> JSONResponse:
        cur = state["container"]
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw.strip():
            parsed = await request.json()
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
                provider_resolver=cur.compress_provider_resolver,
                image_processor=cur.image_processor,
            )
        else:
            with cur.repository.transaction():
                art = cur.repository.set_article_saved(article_id, None)
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        return JSONResponse(
            content={
                "article": _serialize_article_payload(art, cur.config),
                "saved_count": cur.repository.count_saved_articles(),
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
                "Cache-Control": "public, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/issues", response_class=HTMLResponse)
    def list_issues() -> HTMLResponse:
        cur = state["container"]
        issues = cur.repository.list_issues()[: cur.config.reader.max_issues_retained]
        view = cur.repository.get_issue(issues[0].id) if issues else None
        html = cur.renderer.render_issue(
            view,
            issues=issues,
            max_issues_retained=cur.config.reader.max_issues_retained,
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.get("/issues/{issue_id}", response_class=HTMLResponse)
    def get_issue(issue_id: int) -> HTMLResponse:
        cur = state["container"]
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
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.get("/processing", response_class=HTMLResponse)
    def get_processing(msg: str | None = None) -> HTMLResponse:
        cur = state["container"]
        issues = cur.repository.list_issues()
        stages = inspect_all_steps(cur, stage_overrides)
        running = is_run_in_progress()
        html = cur.renderer.render_processing(
            stages,
            message=msg,
            latest_issue_id=issues[0].id if issues else None,
            is_running=running,
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.post("/processing/run/{step_name}", response_model=None)
    async def run_processing_step(step_name: str, request: Request) -> RedirectResponse:
        cur = state["container"]
        if step_name == "run-once":
            if not _spawn_background_run(cur, "manual"):
                msg = "A pipeline task is already running"
            else:
                stage_overrides.clear()
                msg = "Full pipeline started in background"
            return RedirectResponse(url=f"/processing?msg={quote_plus(msg)}", status_code=303)

        step = get_step(step_name)
        if step is None:
            raise HTTPException(status_code=404, detail=f"Unknown step '{step_name}'")
        form = await _read_form(request)
        from_ts = _parse_dt_input(form.get("from_ts"))
        to_ts = _parse_dt_input(form.get("to_ts"))
        if not acquire_run_lock():
            msg = "A pipeline task is already running"
            return RedirectResponse(url=f"/processing?msg={quote_plus(msg)}", status_code=303)

        stage_overrides[step.name] = StageStat(
            stage=step.name,
            step_number=step.step_number,
            title=step.title,
            status="running",
            badge_text="RUNNING",
            headline="Running in background…",
            expanded=True,
            requires_time_range=step.requires_time_range,
        )

        def _run_step_bg(target: PipelineStep) -> None:
            try:
                res = target.run(cur, trigger="manual", from_ts=from_ts, to_ts=to_ts)
                stage_overrides[target.name] = res.stat
            except Exception as exc:
                logger.exception("stage=step_bg step=%s error=%s", target.name, exc)
                stage_overrides[target.name] = StageStat(
                    stage=target.name,
                    step_number=target.step_number,
                    title=target.title,
                    status="error",
                    badge_text="ERROR",
                    headline=f"Failed: {exc}",
                    expanded=True,
                    requires_time_range=target.requires_time_range,
                )
            finally:
                release_run_lock()

        threading.Thread(
            target=_run_step_bg,
            args=(step,),
            daemon=True,
            name=f"rss-distill-step-{step.name}",
        ).start()
        msg = f"Started {step.title} in background"
        return RedirectResponse(url=f"/processing?msg={quote_plus(msg)}", status_code=303)

    @app.get("/diagnostics", response_class=HTMLResponse)
    def get_diagnostics(level: str = "ALL", q: str = "") -> HTMLResponse:
        cur = state["container"]
        view = build_diagnostics_view(cur, level=level, query=q)
        html = cur.renderer.render_diagnostics(
            view,
            level_filter=level.upper(),
            query=q,
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.get("/diagnostics/logs.txt", response_class=PlainTextResponse)
    def download_logs(level: str = "ALL", q: str = "") -> PlainTextResponse:
        return PlainTextResponse(
            content=format_logs_text(level=level, search=q, limit=500),
            headers={"Content-Disposition": 'attachment; filename="rss_distill.log.txt"'},
        )

    @app.get("/settings", response_class=HTMLResponse)
    def get_settings(
        section: str = "feeds",
        msg: str | None = None,
        err: str | None = None,
    ) -> HTMLResponse:
        cur = state["container"]
        sec = get_section(section)
        html = cur.renderer.render_settings(
            cur.config,
            section=sec.id,
            sections=list(SETTINGS_SECTIONS),
            message=msg,
            error=err,
            backups=_list_backups(cfg_path),
            read_only=not is_config_writable(cfg_path),
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.post("/settings/feeds/add", response_model=None)
    async def add_feed(request: Request) -> RedirectResponse | HTMLResponse:
        form = await _read_form(request)
        cur = state["container"]
        try:
            new_feed = FeedConfig(
                name=form.get("name", "").strip(),
                url=form.get("url", "").strip(),
                category=form.get("category", "General").strip() or "General",
                full_content_in_rss=bool(form.get("full_content_in_rss")),
                blocked_regex=[
                    line.strip()
                    for line in form.get("blocked_regex", "").splitlines()
                    if line.strip()
                ],
                compress_provider=form.get("compress_provider", "").strip() or None,
                compress_model=form.get("compress_model", "").strip() or None,
                compress_prompt=form.get("compress_prompt", "").strip() or None,
            )
            updated = AppConfig.model_validate(
                {
                    **cur.config.model_dump(),
                    "feeds": [*cur.config.model_dump()["feeds"], new_feed.model_dump()],
                }
            )
        except ValidationError as exc:
            html = cur.renderer.render_settings(
                cur.config,
                section="feeds",
                error=str(exc),
                backups=_list_backups(cfg_path),
                read_only=not is_config_writable(cfg_path),
                header_status=build_header_status(cur),
            )
            return HTMLResponse(content=html, status_code=400)
        _save_and_reload(updated)
        return RedirectResponse(url="/settings?section=feeds&msg=Feed+added", status_code=303)

    @app.post("/settings/feeds/update", response_model=None)
    async def update_feed(request: Request) -> RedirectResponse | HTMLResponse:
        form = await _read_form(request)
        orig_url = form.get("original_url", "").strip()
        cur = state["container"]
        try:
            new_feeds: list[dict[str, Any]] = []
            for feed in cur.config.feeds:
                if feed.url == orig_url:
                    updated_feed = FeedConfig(
                        name=form.get("name", feed.name).strip() or feed.name,
                        url=feed.url,
                        category=form.get("category", feed.category).strip() or "General",
                        full_content_in_rss=bool(form.get("full_content_in_rss")),
                        blocked_keywords=feed.blocked_keywords,
                        blocked_regex=[
                            line.strip()
                            for line in form.get("blocked_regex", "").splitlines()
                            if line.strip()
                        ],
                        compress_provider=form.get("compress_provider", "").strip() or None,
                        compress_model=form.get("compress_model", "").strip() or None,
                        compress_prompt=form.get("compress_prompt", "").strip() or None,
                    )
                    new_feeds.append(updated_feed.model_dump())
                else:
                    new_feeds.append(feed.model_dump())
            updated = AppConfig.model_validate({**cur.config.model_dump(), "feeds": new_feeds})
        except ValidationError as exc:
            html = cur.renderer.render_settings(
                cur.config,
                section="feeds",
                error=str(exc),
                backups=_list_backups(cfg_path),
                read_only=not is_config_writable(cfg_path),
                header_status=build_header_status(cur),
            )
            return HTMLResponse(content=html, status_code=400)
        _save_and_reload(updated)
        return RedirectResponse(url="/settings?section=feeds&msg=Feed+updated", status_code=303)

    @app.post("/settings/feeds/delete", response_model=None)
    async def delete_feed(request: Request) -> RedirectResponse:
        form = await _read_form(request)
        url = form.get("url", "")
        cur = state["container"]
        remaining = [f for f in cur.config.feeds if f.url != url]
        updated = cur.config.model_copy(update={"feeds": remaining})
        _save_and_reload(updated)
        return RedirectResponse(url="/settings?section=feeds&msg=Feed+removed", status_code=303)

    @app.post("/settings/update", response_model=None)
    async def update_settings(request: Request) -> RedirectResponse | HTMLResponse:
        form = await _read_form(request)
        section_id = form.get("section")
        sec = get_section(section_id or "reader")
        cur = state["container"]
        try:
            updated = apply_form_updates(cur.config, form, section_id=section_id)
            if sec.id == "reader" and updated.reader.refresh_interval_minutes >= 1:
                synced_jobs = [
                    job.model_copy(
                        update={"interval_minutes": updated.reader.refresh_interval_minutes}
                    )
                    if job.name == "ingest"
                    else job
                    for job in updated.scheduler.jobs
                ]
                updated = updated.model_copy(
                    update={"scheduler": updated.scheduler.model_copy(update={"jobs": synced_jobs})}
                )
        except (ValidationError, ValueError) as exc:
            html = cur.renderer.render_settings(
                cur.config,
                section=sec.id,
                error=str(exc),
                backups=_list_backups(cfg_path),
                read_only=not is_config_writable(cfg_path),
                header_status=build_header_status(cur),
            )
            return HTMLResponse(content=html, status_code=400)
        _save_and_reload(updated)
        return RedirectResponse(
            url=f"/settings?section={sec.id}&msg=Settings+saved", status_code=303
        )

    @app.post("/settings/backups/restore", response_model=None)
    async def restore_backup(request: Request) -> RedirectResponse:
        form = await _read_form(request)
        filename = Path(form.get("filename", "")).name
        backup_file = cfg_path.parent / "history" / filename
        if not filename or not backup_file.exists():
            return RedirectResponse(
                url="/settings?section=backups&err=Backup+not+found", status_code=303
            )
        restored = load_config(backup_file)
        _save_and_reload(restored)
        return RedirectResponse(
            url="/settings?section=backups&msg=Backup+restored", status_code=303
        )

    @app.post("/settings/keywords/add", response_model=None)
    async def add_keyword(request: Request) -> RedirectResponse:
        form = await _read_form(request)
        keyword = form.get("keyword", "").strip()
        return_to = form.get("return_to", "/settings?section=rules")
        if not return_to.startswith("/"):
            return_to = "/settings?section=rules"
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
