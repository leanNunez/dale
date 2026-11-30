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

`alive` is also false while a tick has run past `interval` + the drain bound + `STEPS_SECONDS`
(a tick hung on a half-open socket, log D155). A purge that failed `PURGE_TRIES` times in a row
is tried again every `RETRY_SECONDS` (log D156), and `stop` is checked between its batches.

The nightly reset (`Reset`, design §6 steps 1-5, O11) is the reset step: the scheduler hands it
the registry and `wait`, which waits for the drain in slices of `POLL_SECONDS`, writes the
heartbeat every `interval` meanwhile (a drain past 2 minutes never reads "host not reporting")
and ends the wait when `stop` is called (log D154).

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
from dale.apps.demo.tables import PauseReason
from dale.apps.demo.transcripts import Purged, purge_expired
from dale.brain.infrastructure.reset import reset_brain
from dale.erp_sim.infrastructure.seed import el_hornero, reseed
from dale.shared.clock import Clock
from dale.shared.failure_log import fail_closed

TICK_SECONDS: Final = 30.0
STOP_SECONDS: Final = 10.0  # how long `stop` waits for a tick in progress
POLL_SECONDS: Final = 1.0  # a drain wait's slice: `stop` ends it within this
STEPS_SECONDS: Final = 120.0  # a tick's steps besides the drain, each under the statement timeout
RETRY_SECONDS: Final = 300.0  # a reset that failed before its pause; a purge that keeps failing
PURGE_TRIES: Final = 3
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


class _Stopped(BaseException):
    """`stop` was called during a drain wait: the tick ends there, and so does the thread."""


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
    """`beat` writes the counts it is given, `purge` purges the expired rows, given the stop
    flag; `nightly` builds both and the reset over the app engine. `drain` is the registry, set
    by `start`."""

    def __init__(
        self,
        clock: Clock,
        sink: Counts,
        beat: Callable[[Mapping[str, int]], None],
        purge: Callable[[Callable[[], bool]], Purged],
        *,
        reset: ResetStep = _no_reset,
        interval: float = TICK_SECONDS,
        drain_seconds: float = 0.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock, self._sink, self._beat, self._purge = clock, sink, beat, purge
        self._reset, self._interval, self._monotonic = reset, interval, monotonic
        self._hung = interval + drain_seconds + STEPS_SECONDS  # a tick that started earlier hangs
        self.drain: Drain | None = None
        self.reset_failures = self._purge_failures = 0
        self._purged: date | None = None  # the Buenos Aires day of the last purge that succeeded
        self._ticked = self._beaten = self._purge_at = monotonic()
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
        running = self._thread is not None and self._thread.is_alive()
        return running and self._monotonic() - self._ticked <= self._hung

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(STOP_SECONDS)

    def tick(self) -> None:
        self._ticked = self._monotonic()
        for name, step in (
            ("sweep", self._sweep),
            ("beat", self._heartbeat),
            ("reset", self._reset_step),
            ("purge", self._purge_step),
        ):
            self._run_step(name, step)

    def _run_step(self, name: str, step: Callable[[], None]) -> None:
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
        except _Stopped:
            return
        finally:
            if not self._stop.is_set():
                log.critical("demo scheduler stopped: the demo answers demo_paused")

    def _sweep(self) -> None:
        assert self.drain is not None, "started on a registry"
        self.drain.sweep()

    def _heartbeat(self) -> None:
        assert self.drain is not None, "started on a registry"
        self._beaten = self._monotonic()
        live, in_flight = self.drain.live(), self.drain.in_flight()
        failures, full = self._sink.failures, self._sink.full
        self._beat(
            {"live": live, "in_flight": in_flight, "transcript_failures": failures}
            | {"transcript_full": full, "reset_failures": self.reset_failures}
        )

    def _reset_step(self) -> None:
        assert self.drain is not None, "started on a registry"
        try:
            done = self._reset(self.drain, partial(self._wait, self.drain))
        except Exception:
            self.reset_failures += 1
            raise
        self.reset_failures += not done

    def _wait(self, drain: Drain, bound: float) -> bool:
        """`drain.wait_idle(bound)` in slices, beating every `interval` and ending on `stop`."""
        end = self._monotonic() + bound
        while not drain.wait_idle(max(0.0, min(end - self._monotonic(), POLL_SECONDS))):
            if self._stop.is_set():
                raise _Stopped
            if self._monotonic() >= end:
                return False
            if self._monotonic() - self._beaten >= self._interval:
                self._run_step("beat", self._heartbeat)
        return True

    def _purge_step(self) -> None:
        today = day_of(self._clock.now())
        if self._purged == today or self._monotonic() < self._purge_at:
            return
        try:
            gone = self._purge(self._stop.is_set)
        except Exception:
            self._purge_failures += 1
            if self._purge_failures >= PURGE_TRIES:
                self._purge_at = self._monotonic() + RETRY_SECONDS
            raise
        self._purged, self._purge_failures = today, 0
        log.info("demo purge: %d transcripts, %d events, %d counters deleted", *gone)


class Control(Protocol):
    """The control row as the reset sees it (`SqlControl`)."""

    def reset_state(self) -> ResetState: ...

    def pause(self, reason: str) -> Outcome: ...

    def request_reset(self) -> Outcome: ...

    def finish_reset(self, result: str) -> Outcome: ...


class Reset:
    """The nightly reset (design §6, O11, DD32; log D109, D151, D152, D157, D158), due from the
    day's `at` in Buenos Aires until a reset ends after it, whenever a `reset` command is
    pending, and at the first check after a start that finds the demo paused for a reset (S11.9):

    1. pauses for the reason `reset` if the demo runs; that reason is what makes the pause the
       reset's own (log D151), a crash-left one included. A read or pause that fails changes
       nothing, raises (a reset failure) and is not tried again for `RETRY_SECONDS`. Under
       `paused(deploy)` it runs no step, counts one failure and asks for itself
       (`request_reset`), so the deploy's resume hands it that pause (log D172, D177) and it
       runs at the next check (S11.8);
    2. drains; on a timeout it records `drain_timeout`, keeps the pause and reopens (the ids
       stay valid, S11.3);
    3. ends every conversation: their ids answer `demo_reset`;
    4. `reseed`; on a failure it records `reseed_failed`, keeps the pause and reopens (D152);
    5. reopens and records `ok`, lifting the pause in that write only if it is the reset's.
    Each result but a failure under a deploy pause clears a pending request (log D158).
    `end_all` refuses unless the drain found nothing in flight, so `reseed` never runs under a
    live conversation or request."""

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
        self._retry_at, self._started, self._deferred = monotonic(), False, False

    def __call__(self, drain: Drain, wait: Wait) -> bool:
        if self._monotonic() < self._retry_at:
            return True
        try:
            due = self._due(self._control.reset_state())
            took = self._control.pause(RESET) if due else None
        except Exception:
            self._retry_at = self._monotonic() + RETRY_SECONDS
            raise
        self._started = True  # only now: a check that raised looks for a crash-left pause again
        if took is None:
            return True
        if not took.changed and took.state.reason == PauseReason.DEPLOY:
            if self._deferred:
                return True
            self._control.request_reset()  # the deploy's resume hands this reset its pause
            self._deferred = True
            log.warning("demo reset deferred: the demo is paused for a deploy")
            return False
        self._deferred = False
        return self._run(drain, wait)

    def _due(self, row: ResetState) -> bool:
        crashed = not self._started and row.state.paused and row.state.reason == RESET
        local = self._clock.now().astimezone(BUSINESS_ZONE)
        slot = datetime.combine(local.date(), self._at, BUSINESS_ZONE)
        slot -= timedelta(days=slot > local)
        missed = row.last_at is None or row.last_at < slot
        return crashed or missed or row.requested_at is not None

    def _run(self, drain: Drain, wait: Wait) -> bool:
        drain.begin_drain()
        if not wait(self._bound):
            return self._failed(drain, "drain_timeout")
        drain.end_all()
        try:
            self._reseed()
        except Exception as error:
            fail_closed(log, "demo reset reseed failed", error, class_only=True)
            return self._failed(drain, "reseed_failed")
        drain.reopen()
        self._control.finish_reset("ok")
        log.info("demo reset ok")
        return True

    def _failed(self, drain: Drain, result: str) -> bool:
        """Records `result`, then reopens, also when the record fails: the registry never admits
        before the row reads the failure, which a 1 s admit answer could miss (log D158)."""
        try:
            self._control.finish_reset(result)
        finally:
            drain.reopen()
        log.error("demo reset %s: the demo stays paused", result)
        return False


def reseed_demo(engine: sa.Engine) -> None:
    """Design §6 step 4: El Hornero's `erp` rows again (the visitors and their orders go, the
    template stays), then its `brain` rows emptied, handoff notes included, in one transaction,
    so a failure leaves the old set whole (log D158). Neither reaches the `demo` schema: the
    control row, the ledger and the transcripts stay (S11.6)."""
    with engine.begin() as conn:
        reseed(conn)
        reset_brain(conn, el_hornero.COMPANY_ID)


def nightly(engine: sa.Engine, clock: Clock, demo: DemoSettings, sink: Counts) -> Scheduler:
    """The scheduler and its nightly reset over the app engine, under its statement timeout:
    `demo.retention_days` is the host's, which startup holds to the notice's."""
    started: datetime = clock.now()
    heartbeat = partial(beat, engine, clock, started)

    def purge(stopped: Callable[[], bool]) -> Purged:
        return purge_expired(engine, clock, demo.retention_days, stopped=stopped)

    control = SqlControl(engine, clock)
    nightly_reset = Reset(
        control, lambda: reseed_demo(engine), clock, at=demo.reset_at, drain=demo.drain_seconds
    )
    return Scheduler(
        clock, sink, heartbeat, purge, reset=nightly_reset, drain_seconds=demo.drain_seconds
    )
