"""Contract tests for the Scheduler port."""

import asyncio
from collections.abc import Coroutine

import pytest

from rss_distill.adapters.scheduler import AsyncIntervalScheduler
from rss_distill.ports import Scheduler
from tests.fakes import FixedClock, ManualScheduler


def _drive_sync_coroutine(coro: Coroutine[object, object, None]) -> None:
    """Step an in-memory coroutine without creating an OS event-loop socketpair."""
    try:
        coro.send(None)
    except StopIteration:
        return
    finally:
        coro.close()
    pytest.fail("Expected synchronous coroutine completion without awaiting I/O")


class SchedulerContract:
    """Base contract every Scheduler implementation must satisfy."""

    @pytest.fixture
    def scheduler(self) -> Scheduler:
        raise NotImplementedError

    def test_start_and_stop(self, scheduler: Scheduler) -> None:
        async def job() -> None:
            await asyncio.sleep(0)

        scheduler.stop()
        assert scheduler.next_run_at() is None
        scheduler.start(job)
        scheduler.stop()
        assert scheduler.next_run_at() is None


class TestManualScheduler(SchedulerContract):
    @pytest.fixture
    def scheduler(self) -> Scheduler:
        return ManualScheduler()

    def test_manual_scheduler_tick(self) -> None:
        runs = 0

        async def job() -> None:
            nonlocal runs
            runs += 1

        sched = ManualScheduler()
        _drive_sync_coroutine(sched.tick())
        assert runs == 0

        sched.start(job)
        _drive_sync_coroutine(sched.tick())
        assert runs == 1

        sched.stop()
        _drive_sync_coroutine(sched.tick())
        assert runs == 1


class TestAsyncIntervalScheduler(SchedulerContract):
    @pytest.fixture
    def scheduler(self) -> Scheduler:
        return AsyncIntervalScheduler(interval_minutes=60, clock=FixedClock())
