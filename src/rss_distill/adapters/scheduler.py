"""Asyncio interval scheduler adapter."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from typing import Any

from rss_distill.ports import Clock

logger = logging.getLogger(__name__)


class AsyncIntervalScheduler:
    """Scheduler implementation running an asyncio background loop."""

    def __init__(
        self,
        interval_minutes: int,
        clock: Clock,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self._clock = clock
        self._interval_seconds = (
            float(interval_seconds)
            if interval_seconds is not None
            else float(max(0, interval_minutes) * 60)
        )
        self._job: Callable[[], Coroutine[Any, Any, None]] | None = None
        self._task: asyncio.Task[None] | None = None
        self._next_run: datetime | None = None
        self._stopped = False

    def start(self, job: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Start periodic execution on the running asyncio event loop."""
        self.stop()
        self._job = job
        self._stopped = False
        if self._interval_seconds <= 0:
            self._next_run = None
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._next_run = None
            return
        self._next_run = self._clock.now() + timedelta(seconds=self._interval_seconds)
        self._task = loop.create_task(self._loop())

    async def _loop(self) -> None:
        while not self._stopped and self._interval_seconds > 0:
            self._next_run = self._clock.now() + timedelta(seconds=self._interval_seconds)
            try:
                await asyncio.sleep(self._interval_seconds)
            except asyncio.CancelledError:
                break
            if self._stopped or self._job is None:
                break
            try:
                await self._job()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("stage=scheduler_job error=%s", exc)

    def update_interval(self, interval_minutes: int) -> None:
        """Live-update the interval and restart the loop if currently running."""
        new_secs = float(max(0, interval_minutes) * 60)
        if new_secs == self._interval_seconds:
            return
        self._interval_seconds = new_secs
        if self._job is not None and not self._stopped:
            self.start(self._job)

    def stop(self) -> None:
        """Cancel the background task and clear next_run_at."""
        self._stopped = True
        self._next_run = None
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def next_run_at(self) -> datetime | None:
        """Return the next scheduled UTC run time, or None if disabled/stopped."""
        return self._next_run
