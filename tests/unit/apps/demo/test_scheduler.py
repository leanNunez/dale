"""The demo scheduler's tick (design §6; O9 S9.3, O11, W17; log D123, D144-D147): every tick
sweeps the registry and writes the heartbeat with the host counts, both transcript counts
included; the purge runs once per Buenos Aires day, also when the reset step failed; a step's
exception is logged by class only and the next step and tick still run; a dead thread makes
step 6 answer `demo_paused`; a thread that cannot start raises."""

import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, time, timedelta

import pytest

from dale.apps import web_demo
from dale.apps.demo import reset
from dale.apps.demo.control import ControlState, ControlWriteError, Outcome, ResetState
from dale.apps.demo.reset import Drain, Reset, Scheduler, SchedulerError
from dale.apps.demo.transcripts import Purged
from dale.channels.web.errors import WebErrorCode
from tests.support.clocks import Clock, Frozen
from tests.unit.apps.test_web_demo import COUNTERS, REQUEST, Ledger, Switch

TEXT = "Quiero 40 cajas, mi DNI es 30111222"
NOON = datetime(2026, 11, 27, 15, tzinfo=UTC)  # 12:00 of 2026-11-27 in Buenos Aires
WAIT = 5.0


class Registry:
    """The `Drain` the scheduler sees: a counted sweep, live and in-flight counts, idle drains."""

    def __init__(self, log: list[str]) -> None:
        self.log, self.live_count, self.flight = log, 4, 1

    def begin_drain(self) -> None:
        self.log.append("begin_drain")

    def wait_idle(self, timeout: float) -> bool:
        return True

    def reopen(self) -> None:
        self.log.append("reopen")

    def end_all(self) -> None:
        self.log.append("end_all")

    def sweep(self) -> None:
        self.log.append("sweep")

    def live(self) -> int:
        return self.live_count

    def in_flight(self) -> int:
        return self.flight


class Sink:
    failures, full = 2, 3


class Steps:
    """The heartbeat, purge and reset steps a scheduler is built with, each recorded in `log`;
    a step whose name is in `fail` raises an error that quotes a customer."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.beats: list[Mapping[str, int]] = []
        self.fail: set[str] = set()

    def _step(self, name: str) -> None:
        self.log.append(name)
        if name in self.fail:
            raise RuntimeError(TEXT)

    def beat(self, counts: Mapping[str, int]) -> None:
        self.beats.append(counts)
        self._step("beat")

    def purge(self) -> Purged:
        self._step("purge")
        return Purged(1, 2, 3)

    def reset(self, drain: Drain, wait: Callable[[float], bool]) -> bool:
        self._step("reset")
        return True


def scheduler(clock: Frozen | None = None) -> tuple[Scheduler, Steps, Registry]:
    steps = Steps()
    found = Scheduler(clock or Frozen(NOON), Sink(), steps.beat, steps.purge, reset=steps.reset)
    registry = Registry(steps.log)
    found.drain = registry
    return found, steps, registry


def test_each_tick_sweeps_then_writes_the_heartbeat_with_both_transcript_counts() -> None:
    found, steps, registry = scheduler()
    found.tick()
    registry.live_count, registry.flight = 7, 0
    found.tick()
    counts = {"live": 4, "in_flight": 1, "transcript_failures": 2, "transcript_full": 3}
    counts |= {"reset_failures": 0}
    assert steps.beats == [counts, counts | {"live": 7, "in_flight": 0}]
    assert steps.log == ["sweep", "beat", "reset", "purge", "sweep", "beat", "reset"]


def test_the_purge_runs_once_per_buenos_aires_day() -> None:  # S9.3, log D145
    clock = Frozen(NOON)
    found, steps, _ = scheduler(clock)

    def purged_at(at: datetime) -> bool:
        clock.at, before = at, steps.log.count("purge")
        found.tick()
        return steps.log.count("purge") > before

    late = datetime(2026, 11, 28, 1, tzinfo=UTC)  # 22:00 of the 27th there: the UTC day differs
    midnight = datetime(2026, 11, 28, 3, tzinfo=UTC)  # 00:00 of the 28th there
    assert [purged_at(at) for at in (NOON, NOON + timedelta(hours=9), late)] == [1, 0, 0]
    assert [purged_at(at) for at in (midnight - timedelta(seconds=1), midnight)] == [0, 1]
    assert purged_at(midnight + timedelta(hours=23, minutes=59)) is False


def test_the_purge_runs_after_a_failed_reset_which_is_counted() -> None:  # design §6
    found, steps, _ = scheduler()
    steps.fail = {"reset"}
    found.tick()
    assert steps.log == ["sweep", "beat", "reset", "purge"]
    steps.fail = set()
    found.tick()
    assert steps.beats[-1]["reset_failures"] == 1 and found.reset_failures == 1


def test_a_failed_purge_is_tried_again_at_the_next_tick() -> None:  # log D145
    found, steps, _ = scheduler()
    steps.fail = {"purge"}
    found.tick()
    steps.fail = set()
    found.tick()
    found.tick()
    assert steps.log.count("purge") == 2  # failed, then done for the day


@pytest.mark.parametrize("failing", ["sweep", "beat", "reset", "purge"])
def test_a_failing_step_is_logged_by_class_and_the_rest_still_run(
    failing: str, caplog: pytest.LogCaptureFixture
) -> None:
    found, steps, registry = scheduler()

    def broken() -> None:
        steps.log.append("sweep")
        raise RuntimeError(TEXT)

    if failing == "sweep":
        registry.sweep = broken  # type: ignore[method-assign]
    steps.fail = {failing}
    with caplog.at_level(logging.INFO):
        found.tick()
        found.tick()  # the next tick runs too
    assert steps.log[:4] == ["sweep", "beat", "reset", "purge"]
    assert steps.log.count("beat") == 2
    assert f"demo scheduler {failing} failed: RuntimeError" in caplog.messages
    assert TEXT not in caplog.text and "30111222" not in caplog.text


def threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == reset.THREAD]


class Die(BaseException):
    """What no step catches: the thread dies with it."""


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_dead_scheduler_thread_makes_step_6_answer_demo_paused() -> None:  # design §6
    monotonic, ticked, die = Clock(), threading.Event(), threading.Event()

    def beat(counts: Mapping[str, int]) -> None:
        ticked.set()
        assert die.wait(WAIT)
        raise Die

    found = Scheduler(Frozen(NOON), Sink(), beat, lambda: Purged(0, 0), interval=0.0)
    policy = web_demo.Policy(
        Switch(), Ledger(), REQUEST, COUNTERS, alive=found.alive, monotonic=monotonic
    )
    assert not found.alive() and policy.admit() is WebErrorCode.DEMO_PAUSED  # not started yet
    found.start(Registry([]))
    assert ticked.wait(WAIT) and found.alive()
    monotonic.now += web_demo.ADMIT_SECONDS
    assert policy.admit() is None
    [thread] = threads()
    die.set()
    thread.join(WAIT)
    assert not thread.is_alive() and not found.alive()
    monotonic.now += web_demo.ADMIT_SECONDS
    assert policy.admit() is WebErrorCode.DEMO_PAUSED


def test_the_thread_ticks_at_start_and_stop_ends_it() -> None:
    ticked = threading.Event()
    found = Scheduler(Frozen(NOON), Sink(), lambda _: ticked.set(), lambda: Purged(0, 0))
    found.start(Registry([]))
    assert ticked.wait(WAIT) and found.alive()
    found.stop()
    assert not found.alive() and threads() == []


def test_a_thread_that_cannot_start_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class Unstartable(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(reset, "Thread", Unstartable)
    found = Scheduler(Frozen(NOON), Sink(), lambda _: None, lambda: Purged(0, 0))
    with pytest.raises(SchedulerError, match=r"^the demo scheduler did not start$"):
        found.start(Registry([]))
    assert not found.alive()


class Control:
    """The control row as the reset sees it (`SqlControl`), in memory: a call named `fail`
    raises, as a busy or unreachable row does."""

    def __init__(self, last_at: datetime | None = None, requested: datetime | None = None) -> None:
        self.state = ControlState(False, "initial", NOON)
        self.last_at, self.requested, self.fail, self.calls = last_at, requested, "", list[str]()

    def reset_state(self) -> ResetState:
        self._call("read")
        return ResetState(self.state, self.last_at, self.requested)

    def pause(self, reason: str) -> Outcome:
        self._call("pause")
        self.state = ControlState(True, reason, NOON)
        return Outcome(True, self.state)

    def finish_reset(self, result: str) -> Outcome:
        self._call(result)
        self.last_at, self.requested = NOON, None
        if result == "ok" and self.state.reason == "reset":
            self.state = ControlState(False, "reset", NOON)
        return Outcome(True, self.state)

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if name == self.fail:
            raise ControlWriteError("the control row is busy")


def nightly(
    control: Control, now: datetime, monotonic: Clock, at: time = time(4)
) -> tuple[Reset, list[str]]:
    log = list[str]()
    found = Reset(control, lambda: log.append("reseed"), Frozen(now), monotonic, at=at, drain=240.0)
    return found, log


TODAY_4 = datetime(2026, 11, 27, 7, tzinfo=UTC)  # 04:00 of 2026-11-27 in Buenos Aires
YESTERDAY_4 = TODAY_4 - timedelta(days=1)


@pytest.mark.parametrize(
    ("now", "last", "requested", "due"),
    [
        (NOON, YESTERDAY_4, None, True),  # 04:00 was missed: the first tick runs it
        (TODAY_4 - timedelta(minutes=1), YESTERDAY_4, None, False),
        (TODAY_4, YESTERDAY_4, None, True),
        (NOON, TODAY_4, None, False),
        (NOON, TODAY_4, NOON, True),  # the operator's `reset`
        (NOON, None, None, True),
    ],
)
def test_a_reset_is_due_from_the_reset_time_or_when_requested(
    now: datetime, last: datetime | None, requested: datetime | None, due: bool
) -> None:  # design §6, DD32
    control = Control(last, requested)
    found, log = nightly(control, now, Clock())
    registry = Registry(log)
    assert found(registry, registry.wait_idle)
    assert ("reseed" in log) is due and ("pause" in control.calls) is due


def test_the_reset_time_is_read_in_buenos_aires() -> None:  # not on the UTC date
    done = datetime(2026, 11, 27, 2, tzinfo=UTC)  # 23:00 of the 26th there: the last 23:00
    control = Control(done)
    found, log = nightly(control, datetime(2026, 11, 28, 1, tzinfo=UTC), Clock(), at=time(23))
    registry = Registry(log)
    assert found(registry, registry.wait_idle) and log == []  # 22:00 of the 27th there


def test_a_failed_pause_changes_nothing_and_is_tried_again_after_5_minutes() -> None:
    control, monotonic = Control(), Clock(0.0)
    found, log = nightly(control, NOON, monotonic)
    registry = Registry(log)
    control.fail = "pause"
    with pytest.raises(ControlWriteError):
        found(registry, registry.wait_idle)
    monotonic.now = 299.0
    assert found(registry, registry.wait_idle)  # not tried yet
    assert (log, control.calls, control.state.paused) == ([], ["read", "pause"], False)
    control.fail, monotonic.now = "", 300.0
    assert found(registry, registry.wait_idle)
    assert log == ["begin_drain", "end_all", "reseed", "reopen"]
    assert control.calls[2:] == ["read", "pause", "ok"] and not control.state.paused
