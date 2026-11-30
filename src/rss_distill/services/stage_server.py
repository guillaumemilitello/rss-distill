"""gRPC StageService implementation wrapping a registered PipelineStep."""

import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import cast

import grpc

from rss_distill.container import AppContainer
from rss_distill.domain import RunTrigger
from rss_distill.grpc_gen import pipeline_pb2, pipeline_pb2_grpc
from rss_distill.logging_config import current_account_slug, current_request_id
from rss_distill.steps import get_step
from rss_distill.version import get_build_info

logger = logging.getLogger(__name__)
_VALID_TRIGGERS = frozenset({"schedule", "startup", "manual", "cli"})


def _parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class StageServicer(pipeline_pb2_grpc.StageServiceServicer):
    """gRPC servicer exposing one PipelineStep (fetch, extract, rank, compress)."""

    def __init__(
        self,
        *,
        stage_name: str,
        service_name: str,
        container_factory: Callable[[], AppContainer],
    ) -> None:
        self._stage_name = stage_name
        self._service_name = service_name
        self._container_factory = container_factory

    def GetVersion(
        self,
        request: pipeline_pb2.VersionRequest,
        context: grpc.ServicerContext,
    ) -> pipeline_pb2.VersionResponse:
        """Return service name, commit hash, and package version."""
        _ = request, context
        info = get_build_info(self._service_name)
        return pipeline_pb2.VersionResponse(
            service=info.service,
            git_sha=info.git_sha,
            package_version=info.package_version,
        )

    def RunStage(
        self,
        request: pipeline_pb2.RunStageRequest,
        context: grpc.ServicerContext,
    ) -> pipeline_pb2.RunStageResponse:
        """Execute the configured pipeline step with request_id and account scoping."""
        _ = context
        req_id = request.request_id.strip() or current_request_id.get() or str(uuid.uuid4())
        acc_slug = request.account_slug.strip() or current_account_slug.get() or "default"
        raw_trigger = request.trigger.strip() or "manual"
        trigger: RunTrigger = (
            cast(RunTrigger, raw_trigger) if raw_trigger in _VALID_TRIGGERS else "manual"
        )

        tok_req = current_request_id.set(req_id)
        tok_acc = current_account_slug.set(acc_slug)
        container = self._container_factory()
        try:
            account = container.repository.get_account(acc_slug)
            if account is None:
                account = container.repository.upsert_account(
                    acc_slug, acc_slug.title(), container.clock.now()
                )
            step = get_step(self._stage_name)
            if step is None:
                raise ValueError(f"Unknown pipeline stage '{self._stage_name}'")
            logger.info(
                "stage=%s request_id=%s account=%s trigger=%s action=start",
                self._stage_name,
                req_id,
                account.slug,
                trigger,
            )
            from_ts = _parse_iso_utc(request.from_ts)
            to_ts = _parse_iso_utc(request.to_ts)
            result = step.run(container, trigger=trigger, from_ts=from_ts, to_ts=to_ts)
            metrics = {k: v for k, v in result.stat.metrics}
            logger.info(
                "stage=%s request_id=%s account=%s status=%s exit_code=%d",
                self._stage_name,
                req_id,
                account.slug,
                result.stat.status,
                result.exit_code,
            )
            return pipeline_pb2.RunStageResponse(
                ok=result.exit_code == 0,
                stage=self._stage_name,
                status=result.stat.status,
                message=result.message,
                exit_code=result.exit_code,
                request_id=req_id,
                account_id=account.id,
                git_sha=get_build_info(self._service_name).git_sha,
                metrics_json=json.dumps(metrics),
            )
        except Exception as exc:
            logger.exception(
                "stage=%s request_id=%s account=%s error=%s",
                self._stage_name,
                req_id,
                acc_slug,
                exc,
            )
            return pipeline_pb2.RunStageResponse(
                ok=False,
                stage=self._stage_name,
                status="error",
                message=str(exc),
                exit_code=1,
                request_id=req_id,
                account_id=0,
                git_sha=get_build_info(self._service_name).git_sha,
                metrics_json="{}",
            )
        finally:
            container.repository.close()
            current_request_id.reset(tok_req)
            current_account_slug.reset(tok_acc)
