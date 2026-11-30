"""Reusable 24/7 Python gRPC microservice runner template."""

import logging
import signal
import threading
from collections.abc import Callable
from concurrent import futures
from pathlib import Path
from typing import Any

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc

from rss_distill.config import AppConfig
from rss_distill.logging_config import (
    configure_logging,
    current_account_slug,
    current_request_id,
)
from rss_distill.version import get_git_sha

logger = logging.getLogger(__name__)


class RequestContextInterceptor(grpc.ServerInterceptor):  # type: ignore[misc]
    """Populate logging contextvars from incoming gRPC metadata."""

    def intercept_service(
        self,
        continuation: Callable[[grpc.HandlerCallDetails], grpc.RpcMethodHandler | None],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> grpc.RpcMethodHandler | None:
        meta = dict(handler_call_details.invocation_metadata or [])
        req_id = str(meta.get("x-request-id", ""))
        acc_slug = str(meta.get("x-account-slug", ""))
        tok_req = current_request_id.set(req_id)
        tok_acc = current_account_slug.set(acc_slug)
        try:
            return continuation(handler_call_details)
        finally:
            current_request_id.reset(tok_req)
            current_account_slug.reset(tok_acc)


def configure_service_logging(
    service_name: str, config: AppConfig, *, json_format: bool = True
) -> str:
    """Configure per-service rotating JSON logging and return git_sha."""
    git_sha = get_git_sha()
    log_file = Path(config.services.log_dir) / f"{service_name}.log"
    configure_logging(
        config.logging.level,
        file_path=str(log_file),
        max_bytes=config.logging.max_bytes,
        backup_count=config.logging.backup_count,
        ring_buffer_size=config.logging.ring_buffer_size,
        json_format=json_format,
        service_name=service_name,
        git_sha=git_sha,
    )
    return git_sha


def install_shutdown_signals(stop_event: threading.Event) -> None:
    """Register SIGINT and SIGTERM handlers that set stop_event."""

    def _handle(signum: int, _frame: Any) -> None:
        logger.info("signal=%d action=shutdown_requested", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle)


def serve_grpc(
    *,
    service_name: str,
    bind_address: str,
    register_fn: Callable[[grpc.Server], None],
    on_shutdown: Callable[[], None] | None = None,
    max_workers: int = 4,
) -> int:
    """Start a gRPC server with health checks and graceful SIGTERM/SIGINT shutdown."""
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=max_workers),
        interceptors=[RequestContextInterceptor()],
    )
    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    register_fn(server)

    server.add_insecure_port(bind_address)
    server.start()
    health_servicer.set("", health_pb2.HealthCheckResponse.SERVING)
    health_servicer.set(service_name, health_pb2.HealthCheckResponse.SERVING)
    logger.info(
        "service=%s bind=%s git_sha=%s status=serving", service_name, bind_address, get_git_sha()
    )

    stop_event = threading.Event()
    install_shutdown_signals(stop_event)
    stop_event.wait()

    health_servicer.set("", health_pb2.HealthCheckResponse.NOT_SERVING)
    health_servicer.set(service_name, health_pb2.HealthCheckResponse.NOT_SERVING)
    server.stop(grace=10).wait()
    if on_shutdown is not None:
        on_shutdown()
    logger.info("service=%s status=stopped", service_name)
    return 0
