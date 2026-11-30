"""Contract tests for the Clock port."""

from datetime import UTC, datetime

import pytest

from rss_distill.adapters.clock import FrozenClock, SystemClock
from rss_distill.ports import Clock
from tests.fakes import FixedClock


class ClockContract:
    """Base contract every Clock implementation must satisfy."""

    @pytest.fixture
    def clock(self) -> Clock:
        raise NotImplementedError

    def test_returns_utc_aware_datetime(self, clock: Clock) -> None:
        now = clock.now()
        assert now.tzinfo is not None
        assert now.utcoffset() == UTC.utcoffset(now)


class TestSystemClock(ClockContract):
    @pytest.fixture
    def clock(self) -> Clock:
        return SystemClock()


class TestFrozenClock(ClockContract):
    @pytest.fixture
    def clock(self) -> Clock:
        return FrozenClock(datetime(2026, 11, 18, 23, 59, 59, tzinfo=UTC))


class TestFixedClock(ClockContract):
    @pytest.fixture
    def clock(self) -> Clock:
        return FixedClock()

    def test_fixed_clock_advances(self) -> None:
        clock = FixedClock()
        t0 = clock.now()
        t1 = clock.advance(hours=2)
        assert (t1 - t0).total_seconds() == 7200
