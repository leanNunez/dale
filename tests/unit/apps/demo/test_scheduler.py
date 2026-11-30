"""The demo scheduler's tick (design §6; O9 S9.3, O11, W17; log D123, D144-D147): every tick
sweeps the registry and writes the heartbeat with the host counts, both transcript counts
included; the purge runs once per Buenos Aires day, also when the reset step failed; a step's
exception is logged by class only and the next step and tick still run; a dead thread makes
step 6 answer `demo_paused`; a thread that cannot start raises."""

import itertools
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
    """The `Drain` the scheduler sees: a sweep it counts, the live and in-flight counts, and a
    drain that is idle once `clock` reaches `busy_until` (each wait moves the clock)."""

    def __init__(self, log: list[str], clock: Clock | None = None) -> None:
        self.log, self.live_count, self.flight = log, 4, 1
        self.clock, self.busy_until = clock or Clock(), 0.0

    def begin_drain(self) -> None:
        self.log.append("begin_drain")

    def wait_idle(self, timeout: float) -> bool:
        if self.clock.now + timeout >= self.busy_until:
            self.clock.now = max(self.clock.now, self.busy_until)
            return True
        self.clock.now += timeout
        return False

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

    def purge(self, stopped: Callable[[], bool]) -> Purged:
        self.stopped = stopped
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

    found = Scheduler(Frozen(NOON), Sink(), beat, lambda _: Purged(0, 0), interval=0.0)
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
    found = Scheduler(Frozen(NOON), Sink(), lambda _: ticked.set(), lambda _: Purged(0, 0))
    found.start(Registry([]))
    assert ticked.wait(WAIT) and found.alive()
    found.stop()
    assert not found.alive() and threads() == []


def test_a_thread_that_cannot_start_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class Unstartable(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(reset, "Thread", Unstartable)
    found = Scheduler(Frozen(NOON), Sink(), lambda _: None, lambda _: Purged(0, 0))
    with pytest.raises(SchedulerError, match=r"^the demo scheduler did not start$"):
        found.start(Registry([]))
    assert not found.alive()


def test_the_heartbeat_keeps_beating_through_a_drain_longer_than_2_minutes() -> None:
    monotonic, beats = Clock(0.0), list[float]()
    found = Scheduler(
        Frozen(NOON),
        Sink(),
        lambda _: beats.append(monotonic.now),
        lambda _: Purged(0, 0),
        reset=lambda drain, wait: wait(240.0),
        monotonic=monotonic,
        drain_seconds=240.0,
    )
    found.drain = registry = Registry([], monotonic)
    registry.busy_until = 230.0
    found.tick()
    gaps = [later - before for before, later in itertools.pairwise(beats)]
    assert beats[-1] >= 200.0 and max(gaps) <= reset.TICK_SECONDS  # never 2 minutes silent


def test_stop_ends_a_drain_wait_and_nothing_after_it_runs() -> None:
    waiting, done = threading.Event(), list[bool]()

    class Busy(Registry):
        def wait_idle(self, timeout: float) -> bool:
            waiting.set()
            return threading.Event().wait(timeout)  # never idle: each slice runs out

    def nightly(drain: Drain, wait: Callable[[float], bool]) -> bool:
        done.append(wait(1_000.0))
        return True

    found = Scheduler(Frozen(NOON), Sink(), lambda _: None, lambda _: Purged(0, 0), reset=nightly)
    found.start(Busy([]))
    assert waiting.wait(WAIT)
    found.stop()
    assert threads() == [] and done == []


def test_a_tick_hung_past_the_longest_drain_is_not_alive() -> None:  # log D155
    monotonic, hung, go, again = Clock(0.0), threading.Event(), threading.Event(), threading.Event()

    def beat(counts: Mapping[str, int]) -> None:
        if hung.is_set():
            again.set()
            return
        hung.set()
        assert go.wait(WAIT)

    found = Scheduler(
        Frozen(NOON), Sink(), beat, lambda _: Purged(0, 0), interval=0.0, monotonic=monotonic
    )
    found.start(Registry([]))
    assert hung.wait(WAIT) and found.alive()
    monotonic.now = reset.STEPS_SECONDS  # the bound: interval, drain (none here) and the steps
    assert found.alive()
    monotonic.now += 0.5
    assert not found.alive() and threads() != []  # running, but hung
    go.set()
    assert again.wait(WAIT) and found.alive()  # a tick started again
    found.stop()


def test_a_purge_that_keeps_failing_is_tried_every_5_minutes() -> None:  # log D156
    monotonic, steps = Clock(0.0), Steps()
    found = Scheduler(
        Frozen(NOON), Sink(), steps.beat, steps.purge, reset=steps.reset, monotonic=monotonic
    )
    found.drain = Registry(steps.log)
    steps.fail, tried = {"purge"}, list[bool]()
    for at in (0, 30, 60, 90, 359, 360, 389, 659, 660, 690):
        monotonic.now, before = float(at), steps.log.count("purge")
        steps.fail = set() if at == 660 else steps.fail
        found.tick()
        tried.append(steps.log.count("purge") > before)
    assert tried == [True, True, True, False, False, True, False, False, True, False]
    assert not steps.stopped()
    found.stop()
    assert steps.stopped()  # the purge checks it between its batches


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
        if self.state.paused and self.state.reason == "deploy":
            return Outcome(False, self.state)
        self.state = ControlState(True, reason, NOON)
        return Outcome(True, self.state)

    def request_reset(self) -> Outcome:
        self._call("request")
        self.requested = NOON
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


def test_a_reset_deferred_by_a_deploy_asks_for_itself_once() -> None:  # S11.8, log D177
    control = Control(YESTERDAY_4)
    control.state, control.fail = ControlState(True, "deploy", NOON), "request"
    found, log = nightly(control, NOON, Clock())
    registry = Registry(log)
    with pytest.raises(ControlWriteError):
        found(registry, registry.wait_idle)
    control.fail = ""
    assert found(registry, registry.wait_idle) is False  # asked again: one deferral counted
    assert found(registry, registry.wait_idle) and found(registry, registry.wait_idle)
    assert (control.calls.count("request"), control.requested, log) == (2, NOON, [])


def test_the_reset_time_is_read_in_buenos_aires() -> None:  # not on the UTC date
    done = datetime(2026, 11, 27, 2, tzinfo=UTC)  # 23:00 of the 26th there: the last 23:00
    control = Control(done)
    found, log = nightly(control, datetime(2026, 11, 28, 1, tzinfo=UTC), Clock(), at=time(23))
    registry = Registry(log)
    assert found(registry, registry.wait_idle) and log == []  # 22:00 of the 27th there


def test_a_failed_pause_changes_nothing_and_is_tried_again_after_5_minutes() -> None:
    control, monotonic = Control(), Clock(0.0)
    found, log = nightly(control, NOON, monotonic)
    registry = Registry(log, monotonic)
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


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("result", ["drain_timeout", "reseed_failed"])
def test_a_failed_reset_records_its_result_before_it_reopens(result: str, recorded: bool) -> None:
    """Log D158: the registry reopens only after the row says the reset failed, so no create
    passes on a cached `running`; it reopens even when that record fails (log D152)."""
    control, log = Control(), list[str]()
    control.calls, control.fail = log, "" if recorded else result

    def reseed() -> None:
        raise RuntimeError(TEXT)

    found = Reset(control, reseed, Frozen(NOON), Clock(), at=time(4), drain=240.0)
    registry = Registry(log)
    registry.busy_until = 10_000.0 if result == "drain_timeout" else 0.0
    if recorded:
        assert found(registry, registry.wait_idle) is False
    else:
        with pytest.raises(ControlWriteError):
            found(registry, registry.wait_idle)
    assert log[-2:] == [result, "reopen"] and control.state == ControlState(True, "reset", NOON)


def test_a_failed_first_pause_still_finishes_a_crash_left_reset() -> None:  # S11.9, log D158
    control, monotonic = Control(TODAY_4), Clock(0.0)
    control.state, control.fail = ControlState(True, "reset", NOON), "pause"
    found, log = nightly(control, NOON, monotonic)
    registry = Registry(log, monotonic)
    with pytest.raises(ControlWriteError):
        found(registry, registry.wait_idle)
    control.fail, monotonic.now = "", 300.0
    assert found(registry, registry.wait_idle)
    assert "reseed" in log and control.calls[-1] == "ok" and not control.state.paused


def test_after_the_first_check_a_failed_reset_pause_is_not_run_again() -> None:  # S11.9, D157
    control, tries = Control(TODAY_4), list[str]()
    control.state = ControlState(True, "reset", NOON)  # left by the predecessor

    def reseed() -> None:
        tries.append("reseed")
        if len(tries) > 1:
            raise RuntimeError(TEXT)

    found = Reset(control, reseed, Frozen(NOON), Clock(), at=time(4), drain=240.0)
    registry = Registry([])
    assert found(registry, registry.wait_idle) and not control.state.paused  # finished
    control.requested = NOON
    assert found(registry, registry.wait_idle) is False  # fails: `paused(reset)` again
    assert all(found(registry, registry.wait_idle) for _ in range(3))
    assert tries == ["reseed", "reseed"] and control.state == ControlState(True, "reset", NOON)
