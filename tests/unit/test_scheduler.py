"""Unit tests for AsyncIntervalScheduler."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from rss_distill.adapters.scheduler import AsyncIntervalScheduler
from tests.fakes import FixedClock


@pytest.mark.enable_socket  # asyncio.run() creates an internal socketpair on Windows
def test_async_interval_scheduler_ticks_and_recovers_from_errors() -> None:
    clock = FixedClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    sched = AsyncIntervalScheduler(interval_minutes=1, clock=clock, interval_seconds=0.02)
    calls = 0

    async def job() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")

    async def runner() -> None:
        sched.start(job)
        nxt = sched.next_run_at()
        assert nxt == clock.now() + timedelta(seconds=0.02)
        await asyncio.sleep(0.08)
        sched.stop()
        assert sched.next_run_at() is None

    asyncio.run(runner())
    assert calls >= 2


@pytest.mark.enable_socket
def test_async_interval_scheduler_zero_interval_disables_scheduling() -> None:
    clock = FixedClock()
    sched = AsyncIntervalScheduler(interval_minutes=0, clock=clock)

    async def job() -> None:
        return None

    async def runner() -> None:
        sched.start(job)
        assert sched.next_run_at() is None
        sched.update_interval(5)
        assert sched.next_run_at() is not None
        sched.stop()

    asyncio.run(runner())
