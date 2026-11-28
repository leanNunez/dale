"""Clocks the tests move by hand."""


class Clock:
    """A monotonic clock that reads `now` until a test moves it."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now
