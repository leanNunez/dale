"""Clocks the tests move by hand: a monotonic one for deadlines and idle timers, and a frozen
wall clock for the spend day."""

from datetime import UTC, datetime, timedelta

MIDNIGHT = datetime(2026, 11, 27, 3, 0, tzinfo=UTC)  # 00:00 of 2026-11-27 in Buenos Aires


class Clock:
    """A monotonic clock that reads `now` until a test moves it."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Frozen:
    """A wall clock (`.now()`) frozen at noon of `MIDNIGHT`'s day until a test sets `at`."""

    def __init__(self, at: datetime = MIDNIGHT + timedelta(hours=12)) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at
