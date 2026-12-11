"""Unit tests for v2 gRPC services, config-driven scheduler, and JSON logging."""

import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import grpc
import pytest

from rss_distill.config import AppConfig, ScheduledJobConfig, ServicesConfig
from rss_distill.container import AppContainer, build_app
from rss_distill.grpc_gen import pipeline_pb2
from rss_distill.logging_config import configure_logging, current_account_slug, current_request_id
from rss_distill.services import entrypoints
from rss_distill.services.runner import (
    RequestContextInterceptor,
    configure_service_logging,
    serve_grpc,
)
from rss_distill.services.scheduler_svc import SchedulerService
from rss_distill.services.stage_server import StageServicer
from tests.fakes import (
    FakeCompressor,
    FakeHttpClient,
    FakeRenderer,
    FakeRepository,
    FixedClock,
    ManualScheduler,
)


class _FakeStageClient:
    def __init__(self, *, fail_stage: str | None = None, raise_rpc: bool = False) -> None:
        self.calls: list[tuple[str, str, str, str]] = []
        self._fail_stage = fail_stage
        self._raise_rpc = raise_rpc

    def run_stage(
        self,
        *,
        stage: str,
        address: str,
        request_id: str,
        account_slug: str,
        timeout_seconds: int,
    ) -> pipeline_pb2.RunStageResponse:
        _ = timeout_seconds
        self.calls.append((stage, address, request_id, account_slug))
        if self._raise_rpc:
            raise grpc.RpcError("simulated rpc failure")
        ok = stage != self._fail_stage
        return pipeline_pb2.RunStageResponse(
            ok=ok,
            stage=stage,
            status="done" if ok else "error",
            message="ok" if ok else "failed",
            exit_code=0 if ok else 1,
            request_id=request_id,
            account_id=1,
            git_sha="testsha",
            metrics_json="{}",
        )


def test_services_config_address_for_and_validation() -> None:
    cfg = ServicesConfig()
    assert cfg.address_for("fetch") == "127.0.0.1:50051"
    assert cfg.address_for("extract") == "127.0.0.1:50052"
    assert cfg.address_for("compress") == "127.0.0.1:50054"
    with pytest.raises(ValueError, match="Unknown gRPC stage"):
        cfg.address_for("unknown")
    with pytest.raises(ValueError, match="Unknown gRPC stage"):
        cfg.address_for("rank")

    with pytest.raises(ValueError, match="stages must not be empty"):
        ScheduledJobConfig(name="empty", interval_minutes=30, stages=[])


def test_stage_servicer_run_stage_and_get_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RSS_DISTILL_GIT_SHA", "deadbeef")
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    repo = FakeRepository()

    def _factory() -> AppContainer:
        cfg = AppConfig()
        return build_app(
            cfg,
            overrides={
                "clock": clock,
                "http": FakeHttpClient(),
                "compressor": FakeCompressor(),
                "repository": repo,
                "renderer": FakeRenderer(),
                "scheduler": ManualScheduler(),
            },
        )

    servicer = StageServicer(
        stage_name="fetch",
        service_name="fetch-svc",
        container_factory=_factory,
    )
    ver = servicer.GetVersion(pipeline_pb2.VersionRequest(), MagicMock())
    assert ver.service == "fetch-svc"
    assert ver.git_sha == "deadbeef"

    resp = servicer.RunStage(
        pipeline_pb2.RunStageRequest(
            request_id="req-xyz",
            account_slug="work",
            trigger="schedule",
        ),
        MagicMock(),
    )
    assert resp.ok is True
    assert resp.stage == "fetch"
    assert resp.request_id == "req-xyz"
    assert resp.git_sha == "deadbeef"
    assert resp.account_id >= 2
    assert repo.get_account("work") is not None


def test_scheduler_service_ticks_due_jobs_and_stops_on_failure() -> None:
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    cfg = AppConfig.model_validate(
        {
            "scheduler": {
                "jobs": [
                    {
                        "name": "ingest",
                        "interval_minutes": 30,
                        "stages": ["fetch", "extract"],
                        "accounts": ["default"],
                        "enabled": True,
                    },
                    {
                        "name": "disabled",
                        "interval_minutes": 10,
                        "stages": ["compress"],
                        "enabled": False,
                    },
                ]
            }
        }
    )
    client = _FakeStageClient()
    sched = SchedulerService(config=cfg, clock=clock, client=client)

    assert sched.tick() == 1
    assert [c[0] for c in client.calls] == ["fetch", "extract"]
    assert client.calls[0][2] == client.calls[1][2]  # shared request_id across stages

    # Not due yet at +15m
    clock.advance(minutes=15)
    assert sched.tick() == 0

    # Due again at +30m
    clock.advance(minutes=15)
    assert sched.tick() == 1
    assert len(client.calls) == 4

    # Failure in first stage stops the chain before extract
    fail_client = _FakeStageClient(fail_stage="fetch")
    fail_sched = SchedulerService(config=cfg, clock=clock, client=fail_client)
    assert fail_sched.run_job(cfg.scheduler.jobs[0]) is False
    assert [c[0] for c in fail_client.calls] == ["fetch"]

    # RpcError also stops the chain gracefully
    rpc_err_client = _FakeStageClient(raise_rpc=True)
    rpc_sched = SchedulerService(config=cfg, clock=clock, client=rpc_err_client)
    assert rpc_sched.run_job(cfg.scheduler.jobs[0]) is False

    # run_forever exits immediately when stop_event is already set
    stop_event = threading.Event()
    stop_event.set()
    sched.run_forever(stop_event)


def test_service_json_logging_writes_per_service_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RSS_DISTILL_GIT_SHA", "cafebabe")
    cfg = AppConfig.model_validate({"services": {"log_dir": str(tmp_path)}})
    sha = configure_service_logging("fetch-svc", cfg, json_format=True)
    assert sha == "cafebabe"
    logging.getLogger("rss_distill.test").info("hello json")

    log_file = tmp_path / "fetch-svc.log"
    assert log_file.exists()
    line = log_file.read_text(encoding="utf-8").strip().splitlines()[-1]
    parsed = json.loads(line)
    assert parsed["service"] == "fetch-svc"
    assert parsed["git_sha"] == "cafebabe"
    assert parsed["message"] == "hello json"

    # Restore plain logging for subsequent tests
    configure_logging("INFO", file_path=None, json_format=False)


def test_request_context_interceptor_and_serve_grpc(monkeypatch: pytest.MonkeyPatch) -> None:
    interceptor = RequestContextInterceptor()
    seen: list[tuple[str, str]] = []

    def _cont(_details: object) -> str:
        seen.append((current_request_id.get(), current_account_slug.get()))
        return "ok"

    details = SimpleNamespace(
        invocation_metadata=[("x-request-id", "r-42"), ("x-account-slug", "work")]
    )
    assert interceptor.intercept_service(_cont, details) == "ok"
    assert seen == [("r-42", "work")]

    fake_server = MagicMock()
    monkeypatch.setattr("rss_distill.services.runner.grpc.server", lambda *a, **kw: fake_server)
    monkeypatch.setattr(
        "rss_distill.services.runner.install_shutdown_signals",
        lambda ev: ev.set(),
    )
    shutdown_called: list[bool] = []
    rc = serve_grpc(
        service_name="fetch-svc",
        bind_address="127.0.0.1:50051",
        register_fn=lambda _srv: None,
        on_shutdown=lambda: shutdown_called.append(True),
    )
    assert rc == 0
    assert shutdown_called == [True]
    fake_server.start.assert_called_once()
    fake_server.stop.assert_called_once_with(grace=10)


def test_service_entrypoints_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rss_distill.adapters.crypto_aesgcm import generate_master_key

    monkeypatch.setenv("RSS_DISTILL_MASTER_KEY", generate_master_key())
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"server:\n  db_path: {json.dumps(str(tmp_path / 'svc.db'))}\n"
        + "services:\n  log_dir: "
        + json.dumps(str(tmp_path))
        + "\n",
        encoding="utf-8",
    )

    served: list[tuple[str, str]] = []

    def _fake_serve(*, service_name: str, bind_address: str, register_fn: object) -> int:
        _ = register_fn
        served.append((service_name, bind_address))
        return 0

    monkeypatch.setattr(entrypoints, "serve_grpc", _fake_serve)
    assert entrypoints.run_fetch(["--config", str(cfg_file)]) == 0
    assert entrypoints.run_extract(["--config", str(cfg_file)]) == 0
    assert entrypoints.run_compress(["--config", str(cfg_file)]) == 0
    assert [s[0] for s in served] == ["fetch-svc", "extract-svc", "compress-svc"]

    monkeypatch.setattr(entrypoints, "install_shutdown_signals", lambda ev: ev.set())
    assert entrypoints.run_scheduler(["--config", str(cfg_file)]) == 0

    uvicorn_calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "uvicorn.run",
        lambda _app, *, host, port, workers: uvicorn_calls.append((host, port)),
    )
    assert entrypoints.run_web(["--config", str(cfg_file)]) == 0
    assert uvicorn_calls == [("127.0.0.1", 8080)]
    configure_logging("INFO", file_path=None, json_format=False)


def test_scheduler_service_runs_db_retention_cleanup_on_interval() -> None:
    from datetime import timedelta

    from rss_distill.domain import NewArticle

    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    repo = FakeRepository()
    feed = repo.upsert_feed("https://example.com/rss", "Ex", "Tech")
    old_ts = clock.now() - timedelta(days=100)
    [old_art] = repo.insert_articles(
        [
            NewArticle(
                feed_id=feed.id,
                guid="g-old",
                canonical_url="https://example.com/old",
                url_hash="h-old",
                title="Old",
                discovered_at=old_ts,
            )
        ]
    )
    cfg = AppConfig.model_validate(
        {
            "retention": {
                "prune_text_after_days": 30,
                "delete_articles_after_days": 90,
                "cleanup_interval_hours": 24,
            }
        }
    )
    sched = SchedulerService(
        config=cfg,
        clock=clock,
        client=_FakeStageClient(),
        repo_factory=lambda: repo,
    )
    assert sched.is_cleanup_due(clock.now()) is True
    sched.tick()
    assert repo.get_article(old_art.id) is None
    assert sched.is_cleanup_due(clock.now()) is False

    # Not due after 12h, due again after 24h
    clock.advance(hours=12)
    assert sched.is_cleanup_due(clock.now()) is False
    clock.advance(hours=12)
    assert sched.is_cleanup_due(clock.now()) is True

    # Disabled when cleanup_interval_hours == 0
    disabled_cfg = AppConfig.model_validate({"retention": {"cleanup_interval_hours": 0}})
    disabled_sched = SchedulerService(
        config=disabled_cfg,
        clock=clock,
        client=_FakeStageClient(),
        repo_factory=lambda: repo,
    )
    assert disabled_sched.is_cleanup_due(clock.now()) is False


def test_scheduler_service_reloads_config_on_tick() -> None:
    clock = FixedClock(datetime(2026, 5, 1, 12, 0, tzinfo=UTC))
    client = _FakeStageClient()
    configs = [
        AppConfig(
            scheduler={
                "jobs": [ScheduledJobConfig(name="ingest", interval_minutes=30, stages=["fetch"])]
            }
        ),
        AppConfig(
            scheduler={
                "jobs": [
                    ScheduledJobConfig(
                        name="ingest", interval_minutes=10, stages=["fetch"], enabled=False
                    )
                ]
            }
        ),
    ]
    idx = {"i": 0}

    def _loader() -> AppConfig:
        val = configs[idx["i"]]
        idx["i"] = min(idx["i"] + 1, len(configs) - 1)
        return val

    svc = SchedulerService(config=configs[0], clock=clock, client=client, config_loader=_loader)
    assert svc.tick() == 1
    assert svc.tick() == 0
