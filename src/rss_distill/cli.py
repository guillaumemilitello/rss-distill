"""CLI entry points for rss_distill."""

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from pydantic import BaseModel, ConfigDict

from rss_distill.adapters.clock import FrozenClock
from rss_distill.adapters.crypto_aesgcm import generate_master_key
from rss_distill.cli_auth import register_auth_subparser, run_auth_command
from rss_distill.config import AppConfig, ensure_config_file, load_config
from rss_distill.container import LLM_PROVIDERS, build_app, load_symbol
from rss_distill.domain import LLMRequest
from rss_distill.logging_config import configure_logging
from rss_distill.ops import (
    check_feeds,
    format_status_report,
    prune_old_article_text,
    render_preview_from_fixtures,
)
from rss_distill.pipeline import run_once
from rss_distill.ports import LLMError
from rss_distill.steps import get_step
from rss_distill.web import create_app
from rss_distill.web_security import require_secret_cipher


class _PingOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    ok: bool


def _parse_target_date(value: str) -> datetime:
    day = datetime.fromisoformat(value[:10]).date()
    return datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=UTC)


def _is_db_path(path: Path) -> bool:
    return path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}


def _write_json(path: Path | None, payload: Any) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def _run_llm_check(config: AppConfig) -> int:
    all_ok = True
    for name, profile in config.llm.models.items():
        t0 = time.monotonic()
        try:
            cls = load_symbol(LLM_PROVIDERS[profile.provider], extra_hint=profile.provider)
            provider = cls(
                model=profile.model,
                api_key_env=profile.api_key_env,
                timeout_seconds=profile.timeout_seconds,
            )
            resp = provider.generate(
                LLMRequest(
                    task="compress",
                    system="Return only raw JSON matching the schema, with no prose or markdown.",
                    user='Respond with {"ok": true}.',
                    output_schema=_PingOutput,
                    max_output_tokens=256,
                )
            )
            ms = int((time.monotonic() - t0) * 1000)
            sys.stdout.write(
                f"[OK] {name}: {resp.provider}/{resp.model} ({ms} ms, ok={resp.output.ok})\n"
            )
        except (LLMError, RuntimeError, ValueError) as exc:
            ms = int((time.monotonic() - t0) * 1000)
            sys.stdout.write(
                f"[FAIL] {name}: {profile.provider}/{profile.model} ({ms} ms): {exc}\n"
            )
            all_ok = False
    return 0 if all_ok else 1


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path, default=None, help="Path to config.yaml")
    common.add_argument(
        "--log-level",
        default=None,
        help="Log level (DEBUG, INFO, WARNING, ERROR; default: config or RSS_DISTILL_LOG_LEVEL)",
    )

    stage_flags = argparse.ArgumentParser(add_help=False)
    stage_flags.add_argument(
        "--date",
        dest="target_date",
        default=None,
        help="Target calendar day YYYY-MM-DD (full day UTC)",
    )
    stage_flags.add_argument("--db", type=Path, default=None, help="Override SQLite database path")
    stage_flags.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output path: .db/.sqlite overrides DB path; .json writes stage snapshot",
    )

    parser = argparse.ArgumentParser(prog="rss-distill", parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("fetch", "Step 1: Fetch RSS feeds and save new articles"),
        ("extract", "Step 2: Extract full text for pending articles"),
        ("compress", "Step 3: Compress pending articles with LLM and create Issue"),
        ("run-once", "Run full pipeline (fetch -> extract -> compress)"),
        ("serve", "Start the local web UI + scheduler"),
    ):
        sub.add_parser(name, parents=[common, stage_flags], help=help_text)

    sub.add_parser("llm-check", parents=[common], help="Verify configured LLM models")
    sub.add_parser("check-feeds", parents=[common], help="Fetch & parse feeds without DB writes")
    sub.add_parser("status", parents=[common, stage_flags], help="Show runs, feeds, and token cost")

    prune_p = sub.add_parser("prune", parents=[common, stage_flags], help="Prune old article text")
    prune_p.add_argument(
        "--days",
        type=int,
        default=None,
        help="Null article text older than N days (default: retention.prune_text_after_days)",
    )
    prune_p.add_argument(
        "--delete-articles-days",
        type=int,
        default=None,
        help="Delete article rows older than N days (default: retention setting)",
    )

    prev_p = sub.add_parser("preview", parents=[common], help="Render an Issue from fixture files")
    prev_p.add_argument("--fixtures", type=Path, required=True, help="Directory with fixtures")
    prev_p.add_argument("--provider", choices=["fake", "gemini"], default="fake")
    prev_p.add_argument("--output", type=Path, default=Path("preview.html"))
    register_auth_subparser(sub, common)
    return parser


def _resolve_db_and_json(args: argparse.Namespace) -> tuple[Path | None, Path | None]:
    db_path: Path | None = getattr(args, "db", None)
    output: Path | None = getattr(args, "output", None)
    json_out: Path | None = None
    if output is not None:
        if _is_db_path(output):
            db_path = output
        else:
            json_out = output
    return db_path, json_out


def main(argv: list[str] | None = None) -> int:
    """Run the rss-distill CLI."""
    args = _build_parser().parse_args(argv)
    if args.command == "serve":
        ensure_config_file(args.config)
    config = load_config(args.config)
    configure_logging(
        args.log_level or config.logging.level,
        file_path=config.logging.file_path if args.command == "serve" else None,
        max_bytes=config.logging.max_bytes,
        backup_count=config.logging.backup_count,
        ring_buffer_size=config.logging.ring_buffer_size,
    )

    if args.command == "llm-check":
        return _run_llm_check(config)

    if args.command == "auth" and args.auth_command == "generate-key":
        sys.stdout.write(f"RSS_DISTILL_MASTER_KEY={generate_master_key()}\n")
        return 0

    db_override, json_out = _resolve_db_and_json(args)
    if db_override is not None:
        config = config.model_copy(
            update={"server": config.server.model_copy(update={"db_path": str(db_override)})}
        )

    overrides: dict[str, Any] = {}
    if getattr(args, "target_date", None):
        overrides["clock"] = FrozenClock(_parse_target_date(args.target_date))
    container = build_app(config, overrides=overrides)

    try:
        step = get_step(args.command)
        if step is not None:
            res = step.run(container, trigger="cli")
            _write_json(json_out, res.payload)
            return res.exit_code

        if args.command == "check-feeds":
            exit_code, lines = check_feeds(container.config, container.http, container.feed_parser)
            sys.stdout.write("\n".join(lines) + ("\n" if lines else ""))
            return exit_code

        if args.command == "status":
            report = format_status_report(container.config, container.repository, container.clock)
            sys.stdout.write(report + "\n")
            return 0

        if args.command == "prune":
            days = (
                args.days
                if args.days is not None
                else container.config.retention.prune_text_after_days
            )
            del_days = (
                args.delete_articles_days
                if args.delete_articles_days is not None
                else container.config.retention.delete_articles_after_days
            )
            if days < 0 or del_days < 0:
                sys.stderr.write("Error: --days and --delete-articles-days must be >= 0\n")
                return 2
            pruned_art, pruned_runs = prune_old_article_text(
                container.repository,
                container.clock,
                days,
                keep_runs=container.config.retention.max_runs_retained,
                delete_articles_days=del_days,
            )
            sys.stdout.write(
                f"Pruned text from {pruned_art} articles (older than {days}d) "
                f"and {pruned_runs} old runs.\n"
            )
            return 0

        if args.command == "preview":
            out_path = render_preview_from_fixtures(
                args.fixtures,
                provider=args.provider,
                config=container.config,
                renderer=container.renderer,
                clock=container.clock,
                output_path=args.output,
            )
            sys.stdout.write(f"Preview written to {out_path}\n")
            return 0

        if args.command == "run-once":
            result = run_once(
                config=container.config,
                clock=container.clock,
                http=container.http,
                feed_parser=container.feed_parser,
                extractor=container.extractor,
                deduplicator=container.deduplicator,
                compressor=container.compressor,
                repo=container.repository,
                trigger="cli",
            )
            if result is None:
                return 1
            run, issue = result
            issue_view = container.repository.get_issue(issue.id) if issue else None
            _write_json(json_out, issue_view.model_dump(mode="json") if issue_view else None)
            return 1 if run.status == "failed" else 0

        if args.command == "auth":
            return run_auth_command(args, container)

        if args.command == "serve":
            try:
                require_secret_cipher(container)
            except RuntimeError as exc:
                sys.stderr.write(f"Error: {exc}\n")
                return 1
            app = create_app(container, config_path=args.config)
            uvicorn.run(app, host=config.server.host, port=config.server.port, workers=1)
            return 0
    except KeyboardInterrupt:
        sys.stdout.write("\nInterrupted by user.\n")
        return 130
    finally:
        if args.command != "serve":
            container.repository.close()

    return 1


if __name__ == "__main__":
    sys.exit(main())
