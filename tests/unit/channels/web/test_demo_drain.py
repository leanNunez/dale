"""In-flight counting and the drain of the demo registry (W17 S17.5; O11 S11.2; DD43; log D78,
D81, D85-D87): a request counts from its admission until it ends, the sweep skips work in
flight, a drain refuses every request admitted after it with `demo_paused`, `wait_idle` waits for
requests and builds, and `end_all` ends only a drained, idle registry."""

import threading
from collections.abc import Callable

import pytest

from dale.channels.web.conversations import WebConversation
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import DemoRegistry
from dale.shared.customer_input import CustomerText
from tests.unit.channels.web.test_conversations import HELLO, WAIT, FakeBackend, said
from tests.unit.channels.web.test_demo_registry import (
    MINUTE,
    NOT_FOUND,
    A,
    B,
    Clock,
    Factory,
    Policy,
    created,
    demo,
    lent,
    on_thread,
)

PAUSED = WebErrorCode.DEMO_PAUSED
LONG = 60.0  # a `wait_idle` bound no passing test reaches: a missed notify fails at `WAIT`


class Mutex(threading.Condition):
    """The registry's mutex, observed: `waiting` is set whenever a `wait_idle` waits on it, and
    with `gate` set, the `at`-th acquisition by the thread named `gated` signals `arrived` and
    waits for the gate, so a test can act between two of that thread's holds."""

    def __init__(self) -> None:
        super().__init__(threading.Lock())
        self.waiting, self.arrived = threading.Event(), threading.Event()
        self.gate: threading.Event | None = None
        self.at, self._seen = 1, 0

    def __enter__(self) -> bool:
        if self.gate is not None and threading.current_thread().name == "gated":
            self._seen += 1
            if self._seen == self.at:
                gate, self.gate = self.gate, None
                self.arrived.set()
                assert gate.wait(WAIT)
        return super().__enter__()

    def wait(self, timeout: float | None = None) -> bool:
        self.waiting.set()
        return super().wait(timeout)


def observed(monkeypatch: pytest.MonkeyPatch, registry: DemoRegistry) -> Mutex:
    mutex = Mutex()
    monkeypatch.setattr(registry, "_mutex", mutex)
    return mutex


class Waiter:
    """`wait_idle(LONG)` on its own thread; `result` joins it within `WAIT`."""

    def __init__(self, registry: DemoRegistry) -> None:
        self.out: list[bool] = []
        self._thread = threading.Thread(
            target=lambda: self.out.append(registry.wait_idle(LONG)), daemon=True
        )
        self._thread.start()

    def result(self) -> bool:
        self._thread.join(WAIT)
        assert self.out, "wait_idle was not woken by the last end"
        return self.out[0]


def test_a_request_counts_until_it_ends_also_on_an_exception() -> None:
    registry = demo()
    talk = created(registry, A)
    assert registry.wait_idle(0)
    with registry.using(talk.id, B) as found:  # refused: nothing runs, nothing counts
        assert found is NOT_FOUND and registry.wait_idle(0)
    with registry.using(talk.id, A):
        assert not registry.wait_idle(0)
        fresh = created(registry, A)  # ends this one, and its request still runs
        assert not registry.wait_idle(0)
    assert registry.wait_idle(0)
    with pytest.raises(OSError), registry.using(fresh.id, A):
        raise OSError
    assert registry.wait_idle(0)


def test_the_sweep_skips_a_conversation_with_work_in_flight() -> None:  # S17.5
    clock, backend = Clock(), FakeBackend([said([HELLO])])
    registry = DemoRegistry(
        lambda: backend,
        Policy(),
        clock=clock,
        live=1,
        idle_ttl=1800.0,
        concurrent_turns=4,
        conversation_turns=20,
    )
    talk = created(registry, A)
    with registry.using(talk.id, A) as outer:
        with registry.using(talk.id, A):
            clock.now += 31 * MINUTE
            registry.sweep()
        clock.now += 31 * MINUTE  # the inner end touched it; the outer request still runs
        assert registry.create(B) is WebErrorCode.DEMO_BUSY  # a create sweeps too
        assert registry.live() == 1
        assert isinstance(outer, WebConversation)
        reply = outer.turn(CustomerText("hola"))
    assert reply.status == 200
    assert lent(registry, talk.id, A) is talk


def test_a_drain_pauses_every_request_and_reopen_admits_again() -> None:  # S11.2
    factory = Factory()
    registry = demo(factory=factory)
    talk = created(registry, A)
    registry.begin_drain()
    assert lent(registry, talk.id, A) is PAUSED
    assert registry.create(B) is PAUSED and factory.built == 1
    assert lent(registry, talk.id, B) is NOT_FOUND  # step 5 runs before the drain check
    assert registry.wait_idle(0)
    registry.reopen()
    assert lent(registry, talk.id, A) is talk
    assert isinstance(registry.create(B), WebConversation)


@pytest.mark.parametrize("ask", ["using", "create"])
def test_a_request_arriving_as_the_drain_begins_is_paused(
    monkeypatch: pytest.MonkeyPatch, ask: str
) -> None:  # admission and the drain flag share the mutex: no gap
    factory = Factory()
    registry = demo(factory=factory)
    talk = created(registry, A)
    mutex = observed(monkeypatch, registry)
    gate = mutex.gate = threading.Event()
    out: list[object] = []
    run: Callable[[], object] = (
        (lambda: lent(registry, talk.id, A)) if ask == "using" else (lambda: registry.create(B))
    )
    thread = threading.Thread(target=lambda: out.append(run()), name="gated", daemon=True)
    thread.start()
    assert mutex.arrived.wait(WAIT)  # it reached the mutex and is not admitted yet
    registry.begin_drain()
    assert registry.wait_idle(0)
    gate.set()
    thread.join(WAIT)
    assert out == [PAUSED] and factory.built == 1


def test_using_checks_the_drain_and_counts_the_request_in_one_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # log D87: a count in a second hold would let a drain see nothing in flight
    registry = demo()
    talk = created(registry, A)
    mutex = observed(monkeypatch, registry)
    gate = mutex.gate = threading.Event()
    mutex.at = 2  # the request thread's second hold: the one that ends the request
    ran = threading.Event()

    def request() -> None:
        with registry.using(talk.id, A) as found:
            assert found is talk
            ran.set()

    thread = threading.Thread(target=request, name="gated", daemon=True)
    thread.start()
    assert mutex.arrived.wait(WAIT)  # held at its second hold: counted by the first, if one hold
    registry.begin_drain()
    assert not registry.wait_idle(0)  # it was counted by the hold that admitted it
    with pytest.raises(RuntimeError):
        registry.end_all()
    gate.set()
    thread.join(WAIT)
    assert ran.is_set() and registry.wait_idle(0)
    registry.end_all()


def test_wait_idle_waits_for_the_last_request_and_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # S11.2, S11.3
    registry = demo()
    mutex = observed(monkeypatch, registry)
    talk = created(registry, A)
    with registry.using(talk.id, A):
        with registry.using(talk.id, A):
            registry.begin_drain()
            assert on_thread(lambda: registry.wait_idle(0.05)) is False
            mutex.waiting.clear()
            waiter = Waiter(registry)
            assert mutex.waiting.wait(WAIT)
            mutex.waiting.clear()
        assert mutex.waiting.wait(WAIT)  # the first end woke it, and it waits again
        assert not waiter.out
    assert waiter.result() is True


@pytest.mark.parametrize("fails", [False, True])
def test_a_build_pending_at_the_drain_delays_wait_idle_and_never_stays_live(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    factory = Factory()
    factory.gate = threading.Event()
    factory.fail = OSError() if fails else None
    registry = demo(factory=factory)
    mutex = observed(monkeypatch, registry)
    gate = mutex.gate = threading.Event()
    mutex.at = 3  # a hold after the reservation and the commit: a commit after `wait_idle`
    out: list[object] = []

    def build() -> None:
        try:
            out.append(registry.create(A))
        except OSError as failure:
            out.append(failure)

    thread = threading.Thread(target=build, name="gated", daemon=True)
    thread.start()
    with factory.progress:
        assert factory.progress.wait_for(lambda: factory.built == 1, WAIT)
    registry.begin_drain()
    assert registry.create(B) is PAUSED and factory.built == 1
    assert not registry.wait_idle(0)  # the build counts in flight
    waiter = Waiter(registry)
    assert mutex.waiting.wait(WAIT)
    factory.gate.set()
    assert waiter.result() is True
    registry.end_all()
    gate.set()
    thread.join(WAIT)
    assert registry.live() == 0
    if not fails:
        assert isinstance(talk := out[0], WebConversation)
        assert lent(registry, talk.id, A) is WebErrorCode.DEMO_RESET  # a tombstone, not live


def test_end_all_ends_only_a_drained_idle_registry() -> None:  # log D85
    registry = demo()
    talk = created(registry, A)
    with pytest.raises(RuntimeError):
        registry.end_all()  # no drain
    with registry.using(talk.id, A):
        registry.begin_drain()
        with pytest.raises(RuntimeError):
            registry.end_all()  # a request in flight
    registry.reopen()
    with pytest.raises(RuntimeError):
        registry.end_all()  # reopened
    assert lent(registry, talk.id, A) is talk  # nothing was ended
    registry.begin_drain()
    registry.end_all()
    assert lent(registry, talk.id, A) is WebErrorCode.DEMO_RESET


def test_end_all_refuses_while_a_build_holds_its_reserved_slot() -> None:  # log D85
    factory = Factory()
    factory.gate = threading.Event()
    registry = demo(factory=factory)
    thread = threading.Thread(target=lambda: registry.create(A), daemon=True)
    thread.start()
    with factory.progress:
        assert factory.progress.wait_for(lambda: factory.built == 1, WAIT)
    registry.begin_drain()
    with pytest.raises(RuntimeError):
        registry.end_all()  # a build in flight, no request
    factory.gate.set()
    thread.join(WAIT)
    assert registry.wait_idle(0)
    assert registry.live() == 1  # nothing was ended: the build committed live
    registry.end_all()
    assert registry.live() == 0


def test_a_drain_answers_paused_before_busy_on_create() -> None:  # log D86
    registry = demo(live=1)
    created(registry, A)
    assert registry.create(B) is WebErrorCode.DEMO_BUSY
    registry.begin_drain()
    assert registry.create(B) is PAUSED
