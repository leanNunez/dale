"""The demo registry (W17 S17.3, S17.4; O2 S2.2; DD43; log D66, D72, D77, D79-D85): a live cap,
an idle TTL on a fake clock, ownership by session hash only, one conversation per session,
tombstones that answer `demo_reset` to their owner, and one mutex that is never held while a
conversation is lent or a backend is built."""

import threading
from collections.abc import Callable
from uuid import UUID

import pytest

from dale.channels.web import registry as module
from dale.channels.web.conversations import (
    BackendUnavailableError,
    Code,
    ConversationRegistry,
    WebConversation,
)
from dale.channels.web.demo import Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import TOMBSTONES, DemoRegistry
from dale.shared.customer_input import CustomerText, Key, KeyPress
from dale.shared.errors import ErrorCode
from tests.unit.channels.web.test_conversations import (
    DONE,
    HELLO,
    PID,
    SUMMARY,
    WAIT,
    FakeBackend,
    Running,
    code,
    said,
)

MINUTE = 60.0
NOT_FOUND = WebErrorCode.CONVERSATION_NOT_FOUND


def visitor(n: int, ip: str = "203.0.113.7") -> Visitor:
    return Visitor(n.to_bytes(32, "big"), ip)


A, B, C = visitor(1), visitor(2), visitor(3)


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class Factory:
    """Counts its builds; with `gate` set, each build waits for it; `fail` raises once."""

    def __init__(self) -> None:
        self.built = 0
        self.fail: BaseException | None = None
        self.gate: threading.Event | None = None
        self.progress = threading.Condition()

    def __call__(self) -> FakeBackend:
        with self.progress:
            self.built += 1
            self.progress.notify_all()
        if self.gate is not None:
            assert self.gate.wait(WAIT)
        if self.fail is not None:
            failure, self.fail = self.fail, None
            raise failure
        return FakeBackend()


type Answer = WebErrorCode | BaseException | None


class Policy:
    """The demo policy port (design §4 steps 6 and 8): each call is logged, and answers its
    `admits`, `creates` or `turns` (a code, `None` to let the request on, or an exception it
    raises). With `gate` set, a call named `gated` (any call when empty) signals `entered` and
    waits for it."""

    def __init__(self, log: list[str] | None = None) -> None:
        self.log = [] if log is None else log
        self.admits: Answer = None
        self.creates: Answer = None
        self.turns: Answer = None
        self.counted: list[Visitor] = []
        self.turned: list[Visitor] = []
        self.gate: threading.Event | None = None
        self.gated, self.entered = "", threading.Event()

    def admit(self) -> WebErrorCode | None:
        return self._answer("admit", self.admits)

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        self.counted.append(visitor)
        return self._answer("count_create", self.creates)

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        self.turned.append(visitor)
        return self._answer("count_turn", self.turns)

    def _answer(self, name: str, answer: Answer) -> WebErrorCode | None:
        self.log.append(name)
        if self.gate is not None and self.gated in ("", name):
            self.entered.set()
            assert self.gate.wait(WAIT)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def demo(
    live: int = 10,
    clock: Clock | None = None,
    factory: Factory | None = None,
    policy: Policy | None = None,
) -> DemoRegistry:
    return DemoRegistry(
        factory or Factory(),
        policy or Policy(),
        clock=clock or Clock(),
        live=live,
        idle_ttl=1800.0,
        concurrent_turns=4,
        conversation_turns=20,
    )


def created(registry: DemoRegistry, who: Visitor) -> WebConversation:
    talk = registry.create(who)
    assert isinstance(talk, WebConversation)
    return talk


def lent(registry: DemoRegistry, conversation_id: UUID, who: Visitor | None) -> object:
    with registry.using(conversation_id, who) as found:
        return found


def reset(registry: DemoRegistry) -> None:
    """The registry side of the nightly reset (O11): drain, end every conversation, reopen."""
    registry.begin_drain()
    assert registry.wait_idle(0)
    registry.end_all()
    registry.reopen()


def on_thread[T](run: Callable[[], T]) -> T:
    """`run` on its own thread, with a bounded join: a call that blocks fails the test."""
    out: list[T] = []
    thread = threading.Thread(target=lambda: out.append(run()), daemon=True)
    thread.start()
    thread.join(WAIT)
    assert out, "the call blocked"
    return out[0]


def test_an_eleventh_create_is_busy_and_the_ten_stay_live() -> None:  # S17.3
    registry = demo()
    port: ConversationRegistry = registry  # mypy: it meets the port (DD43)
    assert port is registry
    talks = [created(registry, visitor(n)) for n in range(10)]
    assert registry.create(visitor(10)) is WebErrorCode.DEMO_BUSY
    assert [lent(registry, t.id, visitor(n)) for n, t in enumerate(talks)] == talks
    assert registry.live() == 10


def test_idle_29_minutes_is_live_and_30_is_not_found_and_frees_the_slot() -> None:  # S17.4
    clock = Clock()
    registry = demo(live=1, clock=clock)
    talk = created(registry, A)
    clock.now += 29 * MINUTE
    assert registry.create(B) is WebErrorCode.DEMO_BUSY
    assert lent(registry, talk.id, A) is talk  # a request: idle counts again from here
    clock.now += 30 * MINUTE
    assert isinstance(registry.create(B), WebConversation)
    assert lent(registry, talk.id, A) is NOT_FOUND


def test_an_idle_id_is_not_found_with_no_create_in_between() -> None:  # S17.4
    clock = Clock()
    registry = demo(clock=clock)
    talk = created(registry, A)
    clock.now += 30 * MINUTE
    assert lent(registry, talk.id, A) is NOT_FOUND


def test_idle_counts_from_the_end_of_the_last_request() -> None:
    clock = Clock()
    registry = demo(clock=clock)
    talk = created(registry, A)
    with registry.using(talk.id, A):
        clock.now += 10 * MINUTE  # a long turn
    clock.now += 29 * MINUTE
    assert lent(registry, talk.id, A) is talk


def test_the_sweep_ends_idle_conversations_on_its_own() -> None:  # for the scheduler tick
    clock = Clock()
    registry = demo(clock=clock)
    old, fresh = created(registry, A), created(registry, B)
    clock.now += 15 * MINUTE
    assert lent(registry, fresh.id, B) is fresh
    clock.now += 15 * MINUTE
    registry.sweep()
    assert registry.live() == 1
    assert lent(registry, old.id, A) is NOT_FOUND


def test_another_sessions_id_is_not_found_and_keeps_nothing_alive() -> None:  # S2.2
    clock = Clock()
    registry = demo(clock=clock)
    talk = created(registry, A)
    clock.now += 20 * MINUTE
    assert lent(registry, talk.id, B) is NOT_FOUND  # lends nothing, so nothing runs
    assert lent(registry, talk.id, A) is talk
    clock.now += 20 * MINUTE
    assert lent(registry, talk.id, B) is NOT_FOUND  # a probe is no request of the owner
    clock.now += 10 * MINUTE
    assert lent(registry, talk.id, A) is NOT_FOUND


def test_a_conversation_lent_at_29_minutes_stays_live_while_its_request_runs() -> None:  # D83
    clock = Clock()
    registry = demo(live=1, clock=clock)
    talk = created(registry, A)
    clock.now += 29 * MINUTE
    with registry.using(talk.id, A) as found:
        assert found is talk
        clock.now += 2 * MINUTE  # 31 minutes since the create, 2 since the lend
        assert registry.create(B) is WebErrorCode.DEMO_BUSY  # the lend touched it
    assert lent(registry, talk.id, A) is talk


def test_live_does_not_count_an_expired_conversation() -> None:  # status reads it
    clock = Clock()
    registry = demo(clock=clock)
    created(registry, A)
    clock.now += 30 * MINUTE
    assert registry.live() == 0


def test_the_same_session_from_another_address_owns_it() -> None:  # log D66
    registry = demo()
    talk = created(registry, A)
    assert lent(registry, talk.id, Visitor(A.session_hash, "198.51.100.1")) is talk


def test_ownership_is_decided_by_compare_digest(monkeypatch: pytest.MonkeyPatch) -> None:  # D72
    registry = demo()
    talk = created(registry, A)
    calls: list[tuple[bytes, bytes]] = []

    def never(stored: bytes, given: bytes) -> bool:
        calls.append((stored, given))
        return False

    monkeypatch.setattr(module, "compare_digest", never)
    assert lent(registry, talk.id, A) is NOT_FOUND
    assert calls == [(A.session_hash, A.session_hash)]


def test_no_visitor_is_refused() -> None:  # log D77
    factory = Factory()
    registry = demo(factory=factory)
    talk = created(registry, A)
    assert registry.create(None) is WebErrorCode.INVALID_REQUEST
    assert lent(registry, talk.id, None) is NOT_FOUND
    assert factory.built == 1


def test_a_new_conversation_from_the_same_session_ends_its_earlier_one() -> None:
    registry = demo()
    first, other = created(registry, A), created(registry, B)
    second = created(registry, A)
    assert lent(registry, first.id, A) is NOT_FOUND
    assert lent(registry, second.id, A) is second
    assert lent(registry, other.id, B) is other
    assert registry.live() == 2


@pytest.mark.parametrize(
    "failure", [BackendUnavailableError(ErrorCode.RULES_UNAVAILABLE), OSError()]
)
def test_a_failed_build_keeps_the_earlier_one_and_frees_its_slot(failure: Exception) -> None:
    factory = Factory()
    registry = demo(live=2, factory=factory)
    first = created(registry, A)
    factory.fail = failure
    with pytest.raises(type(failure)):
        registry.create(A)
    assert lent(registry, first.id, A) is first
    created(registry, B)
    assert registry.live() == 2


def test_two_concurrent_creates_of_one_session_leave_one_conversation() -> None:
    factory = Factory()
    factory.gate = threading.Event()
    registry = demo(factory=factory)
    results: list[WebConversation | Code] = []

    def ask() -> None:
        found = registry.create(A)
        with factory.progress:
            results.append(found)
            factory.progress.notify_all()

    threads = [threading.Thread(target=ask, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    with factory.progress:  # both are building: neither has committed
        assert factory.progress.wait_for(lambda: factory.built == 2, WAIT)
    factory.gate.set()
    for thread in threads:
        thread.join(WAIT)
    ids = [r.id for r in results if isinstance(r, WebConversation)]
    assert len(ids) == 2 and registry.live() == 1
    assert sum(lent(registry, i, A) is not NOT_FOUND for i in ids) == 1  # only one can be lent


def test_the_press_wait_reaches_the_conversations_press_locks() -> None:
    backend = FakeBackend([said([HELLO, SUMMARY])], [DONE])
    registry = DemoRegistry(
        lambda: backend,
        Policy(),
        clock=Clock(),
        press_wait=0.05,
        live=10,
        idle_ttl=1800.0,
        concurrent_turns=4,
        conversation_turns=20,
    )
    talk = created(registry, A)
    with registry.using(talk.id, A):  # a turn needs its requester (log D91)
        talk.turn(CustomerText("quiero yerba"))
    backend.hold = True
    first = Running(lambda: talk.press(PID))
    try:
        assert backend.entered.wait(WAIT)
        late = on_thread(lambda: talk.press(PID))  # gives up after 0.05 s, not 60 s
        assert (late.status, code(late)) == (409, "conversation_busy")
    finally:
        backend.release.set()
    assert first.done().status == 200
    assert backend.pressed == [KeyPress(Key.DALE, PID)]


def test_a_reset_leaves_tombstones_that_answer_demo_reset_to_their_owner() -> None:
    registry = demo()
    talk, other = created(registry, A), created(registry, B)
    reset(registry)
    assert registry.live() == 0
    assert lent(registry, talk.id, A) is WebErrorCode.DEMO_RESET
    assert lent(registry, other.id, B) is WebErrorCode.DEMO_RESET
    assert lent(registry, talk.id, B) is NOT_FOUND  # another session learns nothing
    fresh = created(registry, A)
    assert lent(registry, fresh.id, A) is fresh


def test_tombstones_keep_the_newest_ten_thousand() -> None:
    assert TOMBSTONES == 10_000
    registry = demo()
    ended: list[UUID] = []
    for _ in range(TOMBSTONES // 10):
        ended += [created(registry, visitor(n)).id for n in range(10)]
        reset(registry)
    assert lent(registry, ended[0], visitor(0)) is WebErrorCode.DEMO_RESET
    newest = created(registry, visitor(0)).id
    reset(registry)
    assert lent(registry, ended[0], visitor(0)) is NOT_FOUND  # the oldest went first
    assert lent(registry, ended[1], visitor(1)) is WebErrorCode.DEMO_RESET
    assert lent(registry, newest, visitor(0)) is WebErrorCode.DEMO_RESET


def test_a_lent_conversation_holds_no_mutex() -> None:  # deadlock with the conversation lock
    registry = demo()
    talk = created(registry, A)
    with registry.using(talk.id, A) as found:
        assert found is talk
        other = on_thread(lambda: created(registry, B))
        assert on_thread(lambda: lent(registry, other.id, B)) is other
        on_thread(registry.sweep)
        on_thread(registry.begin_drain)
        assert on_thread(lambda: registry.wait_idle(0)) is False
        on_thread(registry.reopen)


def test_a_slow_build_holds_no_mutex_and_keeps_its_slot() -> None:
    factory = Factory()
    registry = demo(live=2, factory=factory)
    first = created(registry, A)
    factory.gate = threading.Event()
    building: list[WebConversation | Code] = []
    thread = threading.Thread(target=lambda: building.append(registry.create(B)), daemon=True)
    thread.start()
    with factory.progress:
        assert factory.progress.wait_for(lambda: factory.built == 2, WAIT)
    assert on_thread(lambda: registry.create(C)) is WebErrorCode.DEMO_BUSY  # the slot is held
    assert on_thread(lambda: lent(registry, first.id, A)) is first
    factory.gate.set()
    thread.join(WAIT)
    assert isinstance(building[0], WebConversation) and registry.live() == 2


def test_concurrent_creates_never_pass_the_cap() -> None:
    factory = Factory()
    factory.gate = threading.Event()
    registry = demo(factory=factory)
    results: list[WebConversation | Code] = []

    def ask(n: int) -> None:
        found = registry.create(visitor(n))
        with factory.progress:
            results.append(found)
            factory.progress.notify_all()

    threads = [threading.Thread(target=ask, args=(n,), daemon=True) for n in range(20)]
    for thread in threads:
        thread.start()
    with factory.progress:  # every create is refused or building before any build ends
        assert factory.progress.wait_for(lambda: factory.built + len(results) == 20, WAIT)
    factory.gate.set()
    for thread in threads:
        thread.join(WAIT)
    assert sum(isinstance(r, WebConversation) for r in results) == 10
    assert results.count(WebErrorCode.DEMO_BUSY) == 10
    assert factory.built == 10 and registry.live() == 10
