"""In-flight counting and the drain of the demo registry (W17 S17.5; O11 S11.2; DD43; log D78,
D81, D85-D87): a request counts from its admission until it ends, the sweep skips work in
flight, a drain refuses every request admitted after it with `demo_paused`, `wait_idle` waits for
requests and builds, and `end_all` ends only a drained, idle registry."""

import threading
from collections.abc import Callable
from typing import Literal

import pytest

from dale.channels.web.conversations import WebConversation
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import DemoRegistry, Hooks
from dale.shared.customer_input import CustomerText
from tests.support.clocks import Clock
from tests.unit.channels.web.fakes import (
    HELLO,
    MINUTE,
    NOT_FOUND,
    WAIT,
    A,
    B,
    Factory,
    FakeBackend,
    Policy,
    Waiter,
    created,
    demo,
    lent,
    on_thread,
    said,
)

PAUSED = WebErrorCode.DEMO_PAUSED


class Hold:
    """A `Hooks` point a test holds: the first time the thread named `gated` reaches the start of
    the hook (`before`: the mutex free, the hold not taken) or its end (`after`: the hold done,
    the mutex free again), it signals `arrived` and waits for `go`. Other threads pass."""

    def __init__(self, at: Literal["before", "after"]) -> None:
        self.at, self.arrived, self.go = at, threading.Event(), threading.Event()

    def __enter__(self) -> None:
        self._stop("before")

    def __exit__(self, *exc: object) -> None:
        self._stop("after")

    def _stop(self, edge: str) -> None:
        gated = threading.current_thread().name == "gated"
        if edge == self.at and gated and not self.arrived.is_set():
            self.arrived.set()
            assert self.go.wait(WAIT)


class Edges:
    """A `Hooks` point held at its start and at its end: the two `Hold`s, one per edge."""

    def __init__(self) -> None:
        self.start, self.end = Hold("before"), Hold("after")

    def __enter__(self) -> None:
        self.start.__enter__()

    def __exit__(self, *exc: object) -> None:
        self.end.__exit__(*exc)


def test_a_request_counts_until_it_ends_also_on_an_exception() -> None:
    registry = demo()
    talk = created(registry, A)
    assert registry.wait_idle(0)
    with registry.using(talk.id, B) as found:  # refused: nothing runs, nothing counts
        assert found is NOT_FOUND and registry.wait_idle(0)
    with registry.using(talk.id, A):
        assert not registry.wait_idle(0) and registry.in_flight() == 1  # for the heartbeat
        fresh = created(registry, A)  # ends this one, and its request still runs
        assert not registry.wait_idle(0) and registry.in_flight() == 1
    assert registry.wait_idle(0) and registry.in_flight() == 0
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
        lifetime=7200.0,
        concurrent_turns=4,
        conversation_turns=20,
        conversation_presses=20,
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
def test_a_request_arriving_as_the_drain_begins_is_paused(ask: str) -> None:
    factory, admitting = Factory(), Hold("before")  # admission and the drain flag share a hold
    registry = demo(factory=factory, hooks=Hooks(admit=admitting))
    talk = created(registry, A)
    out: list[object] = []
    run: Callable[[], object] = (
        (lambda: lent(registry, talk.id, A)) if ask == "using" else (lambda: registry.create(B))
    )
    thread = threading.Thread(target=lambda: out.append(run()), name="gated", daemon=True)
    thread.start()
    assert admitting.arrived.wait(WAIT)  # it is about to take the admission hold
    registry.begin_drain()
    assert registry.wait_idle(0)
    admitting.go.set()
    thread.join(WAIT)
    assert out == [PAUSED] and factory.built == 1


def test_using_checks_the_drain_and_counts_the_request_in_one_hold() -> None:
    # log D87: a count in a second hold would let a drain see nothing in flight
    admitted, ending = Hold("after"), Hold("before")
    registry = demo(hooks=Hooks(admit=admitted, end=ending))
    talk = created(registry, A)
    ran = threading.Event()

    def request() -> None:
        with registry.using(talk.id, A) as found:
            assert found is talk
            ran.set()

    thread = threading.Thread(target=request, name="gated", daemon=True)
    thread.start()
    assert admitted.arrived.wait(WAIT)  # the admission hold is over and the body has not run
    registry.begin_drain()
    assert not registry.wait_idle(0)  # it was counted by the hold that admitted it
    with pytest.raises(RuntimeError):
        registry.end_all()
    admitted.go.set()
    assert ending.arrived.wait(WAIT) and ran.is_set()  # the body is done, the end hold is not
    assert not registry.wait_idle(0)  # it counts until the hold that ends it
    ending.go.set()
    thread.join(WAIT)
    assert registry.wait_idle(0)
    registry.end_all()


def test_wait_idle_waits_for_the_last_request_and_times_out() -> None:  # S11.2, S11.3
    waiting = threading.Event()
    registry = demo(hooks=Hooks(waiting=waiting.set))
    talk = created(registry, A)
    with registry.using(talk.id, A):
        with registry.using(talk.id, A):
            registry.begin_drain()
            assert on_thread(lambda: registry.wait_idle(0.05)) is False
            waiting.clear()
            waiter = Waiter(registry)
            assert waiting.wait(WAIT)
            waiting.clear()
        assert waiting.wait(WAIT)  # the first end woke it, and it waits again
        assert not waiter.out
    assert waiter.result() is True


@pytest.mark.parametrize("fails", [False, True])
def test_a_build_pending_at_the_drain_delays_wait_idle_and_never_stays_live(fails: bool) -> None:
    factory, committed, waiting = Factory(), Edges(), threading.Event()
    factory.gate = threading.Event()
    factory.fail = OSError() if fails else None
    registry = demo(factory=factory, hooks=Hooks(commit=committed, waiting=waiting.set))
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
    assert not registry.wait_idle(0) and registry.in_flight() == 1  # the build counts in flight
    waiting.clear()
    waiter = Waiter(registry)
    assert waiting.wait(WAIT)
    factory.gate.set()
    if not fails:
        assert committed.start.arrived.wait(WAIT)
        assert not registry.wait_idle(0)  # still counted: the commit hold has not begun
        committed.start.go.set()
    assert waiter.result() is True  # the commit hold uncounted it: the conversation is live
    registry.end_all()  # a commit in another hold would land after this, and stay live
    committed.end.go.set()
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
