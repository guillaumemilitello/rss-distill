"""Clock adapter implementations."""

from datetime import UTC, datetime


class SystemClock:
    """Clock implementation returning the current UTC time."""

    def now(self) -> datetime:
        """Return the current UTC datetime."""
        return datetime.now(UTC)


class FrozenClock:
    """Clock implementation locked to a fixed UTC datetime (for --as-of)."""

    def __init__(self, fixed_time: datetime) -> None:
        if fixed_time.tzinfo is None:
            fixed_time = fixed_time.replace(tzinfo=UTC)
        self._fixed_time = fixed_time.astimezone(UTC)

    def now(self) -> datetime:
        """Return the locked UTC datetime."""
        return self._fixed_time
