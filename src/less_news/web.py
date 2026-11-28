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

from less_news.config import (
    AppConfig,
    FeedConfig,
    is_config_writable,
    load_config,
    resolve_config_path,
    save_config,
)
from less_news.container import AppContainer, rebuild_for_config
from less_news.domain import ArticlesView, FeedArticleSummary, RunTrigger, StageStat
from less_news.logging_config import format_logs_text, set_log_level
from less_news.pipeline import (
    acquire_run_lock,
    is_run_in_progress,
    release_run_lock,
    run_once,
    should_catch_up,
)
from less_news.settings_schema import SETTINGS_SECTIONS, apply_form_updates, get_section
from less_news.steps import PipelineStep, get_step, inspect_all_steps
from less_news.web_security import (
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
            ranker=container.ranker,
            provider_resolver=container.compress_provider_resolver,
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
        name=f"less-news-{trigger}",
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
            if should_catch_up(
                cur.repository, cur.clock, cur.config.reader.refresh_interval_minutes
            ):
                logger.info("stage=startup action=catch_up_run")
                _spawn_background_run(cur, "startup")

            async def _scheduled_job() -> None:
                await asyncio.to_thread(_run_pipeline_sync, state["container"], "schedule")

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

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        cur = state["container"]
        articles = cur.repository.list_articles_in_range(limit=200)
        feeds_by_id = {f.id: f for f in cur.repository.list_feeds()}
        html = cur.renderer.render_reading(
            ArticlesView(articles=articles, feeds_by_id=feeds_by_id),
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.get("/articles", response_class=HTMLResponse)
    def get_articles(
        from_ts: str | None = None,
        to_ts: str | None = None,
        preset: str = "all",
    ) -> HTMLResponse:
        cur = state["container"]
        resolved_from, resolved_to, resolved_preset = _resolve_article_window(
            from_ts, to_ts, preset, cur.clock.now()
        )
        feeds = cur.repository.list_feeds()
        counts = cur.repository.count_articles_by_feed(
            from_ts=resolved_from,
            to_ts=resolved_to,
        )
        summaries = [
            FeedArticleSummary(
                feed=f,
                article_count=counts.get(f.id, (0, 0, 0))[0],
                extracted_count=counts.get(f.id, (0, 0, 0))[1],
                compressed_count=counts.get(f.id, (0, 0, 0))[2],
            )
            for f in feeds
        ]
        html = cur.renderer.render_articles(
            ArticlesView(
                feed_summaries=summaries,
                feeds_by_id={f.id: f for f in feeds},
                from_ts=resolved_from,
                to_ts=resolved_to,
                preset=resolved_preset,
            ),
            header_status=build_header_status(cur),
        )
        return HTMLResponse(content=html)

    @app.get("/api/articles", response_model=None)
    def api_list_articles(
        feed_id: int | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JSONResponse:
        cur = state["container"]
        safe_limit = max(1, min(limit, 200))
        safe_offset = max(0, offset)
        rows = cur.repository.list_articles_in_range(
            from_ts=_parse_dt_input(from_ts),
            to_ts=_parse_dt_input(to_ts),
            feed_id=feed_id,
            limit=safe_limit + 1,
            offset=safe_offset,
        )
        has_more = len(rows) > safe_limit
        items = [
            {
                "id": a.id,
                "uuid": a.uuid,
                "feed_id": a.feed_id,
                "title": a.title,
                "canonical_url": a.canonical_url,
                "published_at": a.published_at.isoformat() if a.published_at else None,
                "discovered_at": a.discovered_at.isoformat(),
                "status": a.status,
                "image_url": a.image_url,
                "has_image": a.has_image,
                "has_extracted": a.extracted_text is not None,
                "has_compressed": a.compressed_text is not None,
            }
            for a in rows[:safe_limit]
        ]
        return JSONResponse(content={"articles": items, "has_more": has_more})

    @app.get("/api/articles/{article_id}", response_model=None)
    def api_get_article(article_id: int) -> JSONResponse:
        cur = state["container"]
        art = cur.repository.get_article(article_id)
        if art is None:
            raise HTTPException(status_code=404, detail="Article not found")
        payload = art.model_dump(mode="json")
        cost_usd: float | None = None
        if art.compression_model and art.compression_model in cur.config.llm.pricing_per_million:
            pricing = cur.config.llm.pricing_per_million[art.compression_model]
            cost_usd = (
                art.compression_input_tokens * pricing.input
                + art.compression_output_tokens * pricing.output
            ) / 1_000_000
        payload["compression_cost_usd"] = cost_usd
        return JSONResponse(content=payload)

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
            name=f"less-news-step-{step.name}",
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
            headers={"Content-Disposition": 'attachment; filename="less_news.log.txt"'},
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
        mode = form.get("mode", "never")
        return_to = form.get("return_to", "/settings?section=rules")
        if not return_to.startswith("/"):
            return_to = "/settings?section=rules"
        mode_to_key = {
            "always": "always_regex",
            "more": "more_regex",
            "boost": "more_regex",
            "less": "less_regex",
            "never": "never_regex",
            "block": "never_regex",
        }
        target_key = mode_to_key.get(mode, "never_regex")
        cur = state["container"]
        if keyword:
            filters_dict = cur.config.filters.model_dump()
            existing = list(filters_dict[target_key])
            if keyword.lower() not in {k.lower() for k in existing}:
                existing.append(keyword)
            filters_dict[target_key] = existing
            updated = AppConfig.model_validate({**cur.config.model_dump(), "filters": filters_dict})
            _save_and_reload(updated)
        return RedirectResponse(url=return_to, status_code=303)

    return app
