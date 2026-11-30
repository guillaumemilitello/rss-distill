"""Contract tests for the Scheduler port."""

import asyncio

import pytest

from rss_distill.adapters.scheduler import AsyncIntervalScheduler
from rss_distill.ports import Scheduler
from tests.fakes import FixedClock, ManualScheduler


class SchedulerContract:
    """Base contract every Scheduler implementation must satisfy."""

    @pytest.fixture
    def scheduler(self) -> Scheduler:
        raise NotImplementedError

    def test_start_and_stop(self, scheduler: Scheduler) -> None:
        async def job() -> None:
            await asyncio.sleep(0)

        scheduler.start(job)
        scheduler.stop()


class TestManualScheduler(SchedulerContract):
    @pytest.fixture
    def scheduler(self) -> Scheduler:
        return ManualScheduler()

    @pytest.mark.enable_socket  # asyncio.run() creates an internal socketpair on Windows
    def test_manual_scheduler_tick(self) -> None:
        ran = False

        async def job() -> None:
            nonlocal ran
            ran = True

        sched = ManualScheduler()
        sched.start(job)
        asyncio.run(sched.tick())
        assert ran is True


class TestAsyncIntervalScheduler(SchedulerContract):
    @pytest.fixture
    def scheduler(self) -> Scheduler:
        return AsyncIntervalScheduler(interval_minutes=60, clock=FixedClock())
