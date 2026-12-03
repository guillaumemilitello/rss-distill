"""Unit tests for AsyncIntervalScheduler."""

import asyncio
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rss_distill.adapters.scheduler import AsyncIntervalScheduler
from tests.fakes import FixedClock


@pytest.mark.enable_socket  # asyncio.run() creates an internal socketpair on Windows
def test_async_interval_scheduler_ticks_and_recovers_from_errors() -> None:
    clock = FixedClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    sched = AsyncIntervalScheduler(interval_minutes=1, clock=clock, interval_seconds=0.005)
    calls = 0
    second_tick = asyncio.Event()

    async def job() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        second_tick.set()

    async def runner() -> None:
        sched.start(job)
        try:
            nxt = sched.next_run_at()
            assert nxt == clock.now() + timedelta(seconds=0.005)
            await asyncio.wait_for(second_tick.wait(), timeout=1.0)
        finally:
            sched.stop()
        assert sched.next_run_at() is None

    asyncio.run(asyncio.wait_for(runner(), timeout=2.0))
    assert calls >= 2


@pytest.mark.enable_socket
def test_async_interval_scheduler_zero_interval_disables_scheduling() -> None:
    clock = FixedClock()
    sched = AsyncIntervalScheduler(interval_minutes=0, clock=clock)

    async def job() -> None:
        return None

    async def runner() -> None:
        sched.start(job)
        try:
            assert sched.next_run_at() is None
            sched.update_interval(5)
            assert sched.next_run_at() is not None
        finally:
            sched.stop()

    asyncio.run(asyncio.wait_for(runner(), timeout=2.0))


def test_pytest_config_enforces_per_test_timeout() -> None:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    timeout = data["tool"]["pytest"]["ini_options"].get("faulthandler_timeout")
    assert isinstance(timeout, int)
    assert 1 <= timeout <= 30
