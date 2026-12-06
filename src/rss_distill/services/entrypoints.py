"""Console entrypoints for independent 24/7 microservices."""

import argparse
import threading
from pathlib import Path
from typing import cast

import grpc
import uvicorn

from rss_distill.adapters.clock import SystemClock
from rss_distill.adapters.repo_sqlite import SqliteRepository
from rss_distill.config import ensure_config_file, load_config
from rss_distill.container import build_app
from rss_distill.grpc_gen import pipeline_pb2_grpc
from rss_distill.services.runner import (
    configure_service_logging,
    install_shutdown_signals,
    serve_grpc,
)
from rss_distill.services.scheduler_svc import SchedulerService
from rss_distill.services.stage_server import StageServicer
from rss_distill.web import create_app


def _parse_config_arg(argv: list[str] | None = None) -> Path | None:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--config", type=Path, default=None, help="Path to config.yaml")
    args = parser.parse_args(argv)
    return cast(Path | None, args.config)


def _serve_stage(stage_name: str, argv: list[str] | None = None) -> int:
    cfg_path = _parse_config_arg(argv)
    config = load_config(cfg_path)
    service_name = f"{stage_name}-svc"
    configure_service_logging(service_name, config, json_format=True)

    servicer = StageServicer(
        stage_name=stage_name,
        service_name=service_name,
        container_factory=lambda: build_app(load_config(cfg_path)),
    )

    def _register(server: grpc.Server) -> None:
        pipeline_pb2_grpc.add_StageServiceServicer_to_server(servicer, server)  # type: ignore[no-untyped-call]

    return serve_grpc(
        service_name=service_name,
        bind_address=config.services.address_for(stage_name),
        register_fn=_register,
    )


def run_fetch(argv: list[str] | None = None) -> int:
    """Run the fetch gRPC microservice."""
    return _serve_stage("fetch", argv)


def run_extract(argv: list[str] | None = None) -> int:
    """Run the extract gRPC microservice."""
    return _serve_stage("extract", argv)


def run_compress(argv: list[str] | None = None) -> int:
    """Run the compress gRPC microservice."""
    return _serve_stage("compress", argv)


def run_scheduler(argv: list[str] | None = None) -> int:
    """Run the config-driven gRPC scheduler microservice."""
    cfg_path = _parse_config_arg(argv)
    config = load_config(cfg_path)
    configure_service_logging("scheduler-svc", config, json_format=True)
    stop_event = threading.Event()
    install_shutdown_signals(stop_event)
    SchedulerService(
        config=config,
        clock=SystemClock(),
        repo_factory=lambda: SqliteRepository(config.server.db_path),
        config_loader=lambda: load_config(cfg_path),
    ).run_forever(stop_event)
    return 0


def run_web(argv: list[str] | None = None) -> int:
    """Run the FastAPI web UI microservice (scheduler disabled, handled by scheduler-svc)."""
    cfg_path = _parse_config_arg(argv)
    ensure_config_file(cfg_path)
    config = load_config(cfg_path)
    configure_service_logging("web-svc", config, json_format=True)
    container = build_app(config)
    app = create_app(container, config_path=cfg_path, enable_scheduler=False)
    uvicorn.run(app, host=config.server.host, port=config.server.port, workers=1)
    return 0
