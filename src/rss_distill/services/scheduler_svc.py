"""Config-driven 24/7 gRPC scheduler service."""

import logging
import threading
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol, cast

import grpc

from rss_distill.config import AppConfig, ScheduledJobConfig
from rss_distill.domain import CleanupResult
from rss_distill.grpc_gen import pipeline_pb2, pipeline_pb2_grpc
from rss_distill.logging_config import current_account_slug, current_request_id
from rss_distill.pipeline import run_retention_cleanup
from rss_distill.ports import Clock, Repository

logger = logging.getLogger(__name__)


class StageClient(Protocol):
    """Client interface for invoking a remote gRPC stage."""

    def run_stage(
        self,
        *,
        stage: str,
        address: str,
        request_id: str,
        account_slug: str,
        timeout_seconds: int,
    ) -> pipeline_pb2.RunStageResponse: ...


class GrpcStageClient:
    """gRPC client calling StageService.RunStage over loopback."""

    def run_stage(
        self,
        *,
        stage: str,
        address: str,
        request_id: str,
        account_slug: str,
        timeout_seconds: int,
    ) -> pipeline_pb2.RunStageResponse:
        _ = stage
        with grpc.insecure_channel(address) as channel:
            stub = pipeline_pb2_grpc.StageServiceStub(channel)  # type: ignore[no-untyped-call]
            req = pipeline_pb2.RunStageRequest(
                request_id=request_id,
                account_slug=account_slug,
                trigger="schedule",
            )
            metadata = (("x-request-id", request_id), ("x-account-slug", account_slug))
            return cast(
                pipeline_pb2.RunStageResponse,
                stub.RunStage(req, timeout=timeout_seconds, metadata=metadata),
            )


class SchedulerService:
    """Polls configured jobs and invokes stage chains over gRPC."""

    def __init__(
        self,
        *,
        config: AppConfig,
        clock: Clock,
        client: StageClient | None = None,
        repo_factory: Callable[[], Repository] | None = None,
        config_loader: Callable[[], AppConfig] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._client: StageClient = client or GrpcStageClient()
        self._repo_factory = repo_factory
        self._config_loader = config_loader
        self._last_run: dict[str, datetime] = {}
        self._last_cleanup: datetime | None = None

    def is_cleanup_due(self, now: datetime) -> bool:
        """Return True if DB retention cleanup is enabled and its interval has elapsed."""
        hours = self._config.retention.cleanup_interval_hours
        if hours <= 0 or self._repo_factory is None:
            return False
        if self._last_cleanup is None:
            return True
        return (now - self._last_cleanup) >= timedelta(hours=hours)

    def run_cleanup(self) -> CleanupResult | None:
        """Execute DB retention cleanup using the configured repository factory."""
        if self._repo_factory is None:
            return None
        repo = self._repo_factory()
        try:
            return run_retention_cleanup(
                config=self._config,
                clock=self._clock,
                repo=repo,
            )
        except Exception as exc:
            logger.exception("service=scheduler-svc stage=cleanup error=%s", exc)
            return None
        finally:
            repo.close()

    def is_due(self, job: ScheduledJobConfig, now: datetime) -> bool:
        """Return True if an enabled job has never run or its interval has elapsed."""
        if not job.enabled:
            return False
        last = self._last_run.get(job.name)
        if last is None:
            return True
        return (now - last) >= timedelta(minutes=job.interval_minutes)

    def run_job(self, job: ScheduledJobConfig) -> bool:
        """Execute all configured stages for each account in the job."""
        all_ok = True
        for account_slug in job.accounts:
            req_id = str(uuid.uuid4())
            tok_req = current_request_id.set(req_id)
            tok_acc = current_account_slug.set(account_slug)
            try:
                for stage in job.stages:
                    address = self._config.services.address_for(stage)
                    logger.info(
                        "job=%s stage=%s address=%s request_id=%s account=%s action=dispatch",
                        job.name,
                        stage,
                        address,
                        req_id,
                        account_slug,
                    )
                    try:
                        resp = self._client.run_stage(
                            stage=stage,
                            address=address,
                            request_id=req_id,
                            account_slug=account_slug,
                            timeout_seconds=self._config.services.rpc_timeout_seconds,
                        )
                    except grpc.RpcError as exc:
                        logger.error(
                            "job=%s stage=%s request_id=%s account=%s rpc_error=%s",
                            job.name,
                            stage,
                            req_id,
                            account_slug,
                            exc,
                        )
                        all_ok = False
                        break
                    logger.info(
                        "job=%s stage=%s request_id=%s ok=%s status=%s msg=%s",
                        job.name,
                        stage,
                        req_id,
                        resp.ok,
                        resp.status,
                        resp.message,
                    )
                    if not resp.ok:
                        all_ok = False
                        break
            finally:
                current_request_id.reset(tok_req)
                current_account_slug.reset(tok_acc)
        return all_ok

    def tick(self) -> int:
        """Run all due jobs and DB retention cleanup once; return count of jobs executed."""
        if self._config_loader is not None:
            try:
                self._config = self._config_loader()
            except Exception as exc:
                logger.warning("service=scheduler-svc action=config_reload error=%s", exc)
        now = self._clock.now()
        executed = 0
        for job in self._config.scheduler.jobs:
            if self.is_due(job, now):
                self._last_run[job.name] = now
                self.run_job(job)
                executed += 1
        if self.is_cleanup_due(now):
            self._last_cleanup = now
            self.run_cleanup()
        return executed

    def run_forever(self, stop_event: threading.Event) -> None:
        """Loop until stop_event is set, ticking at poll_seconds."""
        poll = float(self._config.scheduler.poll_seconds)
        logger.info(
            "service=scheduler-svc jobs=%d poll_seconds=%s status=running",
            len(self._config.scheduler.jobs),
            poll,
        )
        while not stop_event.is_set():
            self.tick()
            stop_event.wait(timeout=poll)
        logger.info("service=scheduler-svc status=stopped")
