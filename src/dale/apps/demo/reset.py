"""The demo's scheduler (design §6, DD32; O9 S9.3, O11, W17; log D144-D147): one thread in the
web host that ticks every `TICK_SECONDS`, first as it starts. Each tick, in order:

1. sweeps the registry's idle and old conversations (W17);
2. writes the heartbeat with the host counts (`status.beat`): live and in-flight from the
   registry, `transcript_failures` and `transcript_full` from the transcript sink (log D123),
   and this scheduler's `reset_failures`;
3. runs the reset step, which decides itself whether a reset is due (`Reset`; a raise or a
   failed reset counts a reset failure);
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
import time
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from functools import partial
from threading import Event, Thread
from typing import Final, Protocol

import sqlalchemy as sa

from dale.apps.demo.control import RESET, Outcome, ResetState, SqlControl
from dale.apps.demo.day import BUSINESS_ZONE, day_of
from dale.apps.demo.settings import DemoSettings
from dale.apps.demo.status import beat
from dale.apps.demo.transcripts import Purged, purge_expired
from dale.brain.infrastructure.reset import reset_brain
from dale.erp_sim.infrastructure.seed import el_hornero, reseed
from dale.shared.clock import Clock
from dale.shared.failure_log import fail_closed

TICK_SECONDS: Final = 30.0
STOP_SECONDS: Final = 10.0  # how long `stop` waits for a tick in progress
RETRY_SECONDS: Final = 300.0  # a reset that failed before its pause
THREAD: Final = "demo-scheduler"
log = logging.getLogger(__name__)


class SchedulerError(RuntimeError):
    """The scheduler thread did not start: the host exits 2."""


class Drain(Protocol):
    """The registry as the scheduler and the nightly reset see it (`DemoRegistry`)."""

    def sweep(self) -> None: ...

    def live(self) -> int: ...

    def in_flight(self) -> int: ...

    def begin_drain(self) -> None: ...

    def wait_idle(self, timeout: float) -> bool: ...

    def reopen(self) -> None: ...

    def end_all(self) -> None: ...


type Wait = Callable[[float], bool]  # waits up to that many seconds for an idle registry
type ResetStep = Callable[[Drain, Wait], bool]  # False: a reset failure, counted


class Counts(Protocol):
    """The transcript sink's counts (`web_demo.Transcripts`): writes that raised, writes refused
    at the event cap."""

    @property
    def failures(self) -> int: ...

    @property
    def full(self) -> int: ...


def _no_reset(drain: Drain, wait: Wait) -> bool:
    return True


class Scheduler:
    """`beat` writes the counts it is given, `purge` purges the expired rows; `nightly`
    builds both and the reset over the app engine. `drain` is the registry, set
    by `start`."""

    def __init__(
        self,
        clock: Clock,
        sink: Counts,
        beat: Callable[[Mapping[str, int]], None],
        purge: Callable[[], Purged],
        *,
        reset: ResetStep = _no_reset,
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
        assert self.drain is not None, "started on a registry"
        try:
            done = self._reset(self.drain, self.drain.wait_idle)
        except Exception:
            self.reset_failures += 1
            raise
        self.reset_failures += not done

    def _purge_step(self) -> None:
        today = day_of(self._clock.now())
        if self._purged == today:
            return
        gone = self._purge()
        self._purged = today
        log.info("demo purge: %d transcripts, %d events, %d counters deleted", *gone)


class Control(Protocol):
    """The control row as the reset sees it (`SqlControl`)."""

    def reset_state(self) -> ResetState: ...

    def pause(self, reason: str) -> Outcome: ...

    def finish_reset(self, result: str) -> Outcome: ...


class Reset:
    """The nightly reset (design §6, O11, DD32; log D109, D151, D152), due from the day's `at`
    in Buenos Aires until a reset ends after it, and whenever a `reset` command is pending:

    1. pauses for the reason `reset` if the demo runs; that reason is what makes the pause the
       reset's own (log D151). A read or pause that fails changes nothing, raises (a reset
       failure) and is not tried again for `RETRY_SECONDS`;
    2. drains; on a timeout it reopens (the ids stay valid), records `drain_timeout` and keeps
       the pause (S11.3);
    3. ends every conversation: their ids answer `demo_reset`;
    4. `reseed`; on a failure it reopens (log D152), records `reseed_failed`, keeps the pause;
    5. reopens and records `ok`, lifting the pause in that write only if it is the reset's.
    Each result clears a pending request. `end_all` refuses unless the drain found nothing in
    flight, so `reseed` never runs under a live conversation or request."""

    def __init__(
        self,
        control: Control,
        reseed: Callable[[], None],
        clock: Clock,
        monotonic: Callable[[], float] = time.monotonic,
        *,
        at: clock_time,
        drain: float,
    ) -> None:
        self._control, self._reseed = control, reseed
        self._clock, self._monotonic = clock, monotonic
        self._at, self._bound = at, drain
        self._retry_at = monotonic()

    def __call__(self, drain: Drain, wait: Wait) -> bool:
        if self._monotonic() < self._retry_at:
            return True
        try:
            if not self._due(self._control.reset_state()):
                return True
            self._control.pause(RESET)
        except Exception:
            self._retry_at = self._monotonic() + RETRY_SECONDS
            raise
        return self._run(drain, wait)

    def _due(self, row: ResetState) -> bool:
        local = self._clock.now().astimezone(BUSINESS_ZONE)
        slot = datetime.combine(local.date(), self._at, BUSINESS_ZONE)
        slot -= timedelta(days=slot > local)
        missed = row.last_at is None or row.last_at < slot
        return missed or row.requested_at is not None

    def _run(self, drain: Drain, wait: Wait) -> bool:
        drain.begin_drain()
        if not wait(self._bound):
            drain.reopen()
            return self._failed("drain_timeout")
        drain.end_all()
        try:
            self._reseed()
        except Exception as error:
            fail_closed(log, "demo reset reseed failed", error, class_only=True)
            drain.reopen()
            return self._failed("reseed_failed")
        drain.reopen()
        self._control.finish_reset("ok")
        log.info("demo reset ok")
        return True

    def _failed(self, result: str) -> bool:
        self._control.finish_reset(result)
        log.error("demo reset %s: the demo stays paused", result)
        return False


def reseed_demo(engine: sa.Engine) -> None:
    """Design §6 step 4: El Hornero's `erp` rows again (the visitors and their orders go, the
    template stays), then its `brain` rows emptied, handoff notes included. Neither reaches the
    `demo` schema: the control row, the ledger and the transcripts stay (S11.6)."""
    reseed(engine)
    reset_brain(engine, el_hornero.COMPANY_ID)


def nightly(engine: sa.Engine, clock: Clock, demo: DemoSettings, sink: Counts) -> Scheduler:
    """The scheduler and its nightly reset over the app engine, under its statement timeout:
    `demo.retention_days` is the host's, which startup holds to the notice's."""
    started: datetime = clock.now()
    heartbeat = partial(beat, engine, clock, started)
    purge = partial(purge_expired, engine, clock, demo.retention_days)
    control = SqlControl(engine, clock)
    nightly_reset = Reset(
        control, lambda: reseed_demo(engine), clock, at=demo.reset_at, drain=demo.drain_seconds
    )
    return Scheduler(clock, sink, heartbeat, purge, reset=nightly_reset)
