"""The demo's scheduler (design §6, DD32; O9 S9.3, O11, W17; log D144-D147): one thread in the
web host that ticks every `TICK_SECONDS`, first as it starts. Each tick, in order:

1. sweeps the registry's idle and old conversations (W17);
2. writes the heartbeat with the host counts (`status.beat`): live and in-flight from the
   registry, `transcript_failures` and `transcript_full` from the transcript sink (log D123),
   and this scheduler's `reset_failures`;
3. runs the reset step, which decides itself whether a reset is due (the nightly reset fills
   it in; a raise counts a reset failure);
4. once per Buenos Aires day, the first tick of each day, runs `purge_expired` (O9 "at least
   nightly"): a step of its own, so a failed or skipped reset never skips it, and marked done
   only when it succeeded, so a failed purge runs again at the next tick (log D145).

Each step catches its own exception and logs its class only (a driver's message may quote a
statement's parameters), so the next step and the next tick still run. A thread that dies
anyway is no longer `alive`, and the web policy then answers `demo_paused` (step 6, fail
closed); one that cannot start raises `SchedulerError`, and the host exits 2.

The registry is the channel's; this package may not import it (contract 13), so the scheduler
sees it through `Drain`, and the sink through `Counts`."""

import logging
from collections.abc import Callable, Mapping
from datetime import date, datetime
from functools import partial
from threading import Event, Thread
from typing import Final, Protocol

import sqlalchemy as sa

from dale.apps.demo.day import day_of
from dale.apps.demo.status import beat
from dale.apps.demo.transcripts import Purged, purge_expired
from dale.shared.clock import Clock
from dale.shared.failure_log import fail_closed

TICK_SECONDS: Final = 30.0
STOP_SECONDS: Final = 10.0  # how long `stop` waits for a tick in progress
THREAD: Final = "demo-scheduler"
log = logging.getLogger(__name__)


class SchedulerError(RuntimeError):
    """The scheduler thread did not start: the host exits 2."""


class Drain(Protocol):
    """The registry as the scheduler sees it (`DemoRegistry`); the nightly reset adds its drain."""

    def sweep(self) -> None: ...

    def live(self) -> int: ...

    def in_flight(self) -> int: ...


class Counts(Protocol):
    """The transcript sink's counts (`web_demo.Transcripts`): writes that raised, writes refused
    at the event cap."""

    @property
    def failures(self) -> int: ...

    @property
    def full(self) -> int: ...


def _no_reset() -> None:
    return None


class Scheduler:
    """`beat` writes the counts it is given and `purge` purges the expired rows; `nightly` builds
    both over the app engine. `drain` is the registry, set by `start`."""

    def __init__(
        self,
        clock: Clock,
        sink: Counts,
        beat: Callable[[Mapping[str, int]], None],
        purge: Callable[[], Purged],
        *,
        reset: Callable[[], None] = _no_reset,
        interval: float = TICK_SECONDS,
    ) -> None:
        self._clock, self._sink, self._beat, self._purge = clock, sink, beat, purge
        self._reset, self._interval = reset, interval
        self.drain: Drain | None = None
        self.reset_failures = 0
        self._purged: date | None = None  # the Buenos Aires day of the last purge that succeeded
        self._stop = Event()
        self._thread: Thread | None = None

    def start(self, drain: Drain) -> None:
        self.drain = drain
        thread = Thread(target=self._run, name=THREAD, daemon=True)
        try:
            thread.start()
        except RuntimeError:
            raise SchedulerError("the demo scheduler did not start") from None
        self._thread = thread

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(STOP_SECONDS)

    def tick(self) -> None:
        for name, step in (
            ("sweep", self._sweep),
            ("beat", self._heartbeat),
            ("reset", self._reset_step),
            ("purge", self._purge_step),
        ):
            try:
                step()
            except Exception as error:
                fail_closed(log, f"demo scheduler {name} failed", error, class_only=True)

    def _run(self) -> None:
        try:
            while True:
                self.tick()
                if self._stop.wait(self._interval):
                    return
        finally:
            if not self._stop.is_set():
                log.critical("demo scheduler stopped: the demo answers demo_paused")

    def _sweep(self) -> None:
        assert self.drain is not None, "started on a registry"
        self.drain.sweep()

    def _heartbeat(self) -> None:
        assert self.drain is not None, "started on a registry"
        live, in_flight = self.drain.live(), self.drain.in_flight()
        failures, full = self._sink.failures, self._sink.full
        self._beat(
            {"live": live, "in_flight": in_flight, "transcript_failures": failures}
            | {"transcript_full": full, "reset_failures": self.reset_failures}
        )

    def _reset_step(self) -> None:
        try:
            self._reset()
        except Exception:
            self.reset_failures += 1
            raise

    def _purge_step(self) -> None:
        today = day_of(self._clock.now())
        if self._purged == today:
            return
        gone = self._purge()
        self._purged = today
        log.info("demo purge: %d transcripts, %d events, %d counters deleted", *gone)


def nightly(engine: sa.Engine, clock: Clock, retention_days: int, sink: Counts) -> Scheduler:
    """The scheduler over the app engine, under its statement timeout: `retention_days` is the
    host's, which startup holds to the notice's."""
    started: datetime = clock.now()
    heartbeat = partial(beat, engine, clock, started)
    purge = partial(purge_expired, engine, clock, retention_days)
    return Scheduler(clock, sink, heartbeat, purge)
