"""The demo registry (W17 S17.3, S17.4; O2 S2.2; DD43; log D66, D72, D77, D79-D85): a live cap,
an idle TTL on a fake clock, ownership by session hash only, one conversation per session,
tombstones that answer `demo_reset` to their owner, and one mutex that is never held while a
conversation is lent or a backend is built."""

import threading
from uuid import UUID

import pytest

from dale.channels.web import registry as module
from dale.channels.web.conversations import (
    BackendUnavailableError,
    Code,
    ConversationRegistry,
    InMemoryRegistry,
    Reply,
    WebConversation,
)
from dale.channels.web.demo import Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import TOMBSTONES, DemoRegistry
from dale.shared.customer_input import CustomerText, Key, KeyPress
from dale.shared.errors import ErrorCode
from tests.support.clocks import Clock
from tests.unit.channels.web.fakes import (
    DONE,
    HELLO,
    MINUTE,
    NOT_FOUND,
    OTHER,
    PID,
    SUMMARY,
    WAIT,
    A,
    B,
    C,
    Factory,
    FakeBackend,
    Policy,
    Running,
    code,
    created,
    demo,
    lent,
    on_thread,
    reset,
    said,
    types,
    visitor,
)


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
    assert code(pressed(registry, talk, OTHER)) == "proposal_not_found"  # idle counts from here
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
    registry = demo(clock=clock, factory=lambda: FakeBackend([said([HELLO])]))
    talk = created(registry, A)
    with registry.using(talk.id, A):
        talk.turn(CustomerText("hola"))  # admitted: it touches as it ends (log D123)
        clock.now += 10 * MINUTE  # a long turn
    clock.now += 29 * MINUTE
    assert lent(registry, talk.id, A) is talk


def test_the_sweep_ends_idle_conversations_on_its_own() -> None:  # for the scheduler tick
    clock = Clock()
    registry = demo(clock=clock)
    old, fresh = created(registry, A), created(registry, B)
    clock.now += 15 * MINUTE
    with registry.using(fresh.id, B):
        fresh.press(OTHER)  # admitted: it touches (log D123)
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
    pressed(registry, talk, OTHER)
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
        assert found is talk and code(talk.press(OTHER)) == "proposal_not_found"
        clock.now += 2 * MINUTE  # 31 minutes since the create, 2 since the lend
        assert registry.create(B) is WebErrorCode.DEMO_BUSY  # in flight: not swept (S17.5)
    assert lent(registry, talk.id, A) is talk


@pytest.mark.parametrize(  # past the press cap, refused by its daily counter, a cancel (D123)
    ("call", "arg"), [("press", OTHER), ("turn", CustomerText("hola")), ("cancel", PID)]
)
def test_refused_requests_29_minutes_apart_keep_nothing_alive(call: str, arg: object) -> None:
    clock, policy = Clock(), Policy()
    policy.turns = WebErrorCode.RATE_LIMITED
    registry = demo(clock=clock, policy=policy, presses=0)
    talk, seen = created(registry, A), list[object]()
    for _ in range(48):  # a day of them, as in the review's probe
        clock.now += 29 * MINUTE
        with registry.using(talk.id, A) as found:
            seen.append(code(getattr(talk, call)(arg)) if found is talk else found)
    assert seen[0] in ("rate_limited", None) and seen[1:] == [NOT_FOUND] * 47


def test_the_lifetime_ends_a_busy_conversation_once_nothing_is_in_flight() -> None:  # D123
    clock = Clock()
    registry = demo(live=1, clock=clock)
    talk = created(registry, A)
    for _ in range(5):  # each admitted press touches it: 100 minutes, past three idle TTLs
        clock.now += 20 * MINUTE
        assert code(pressed(registry, talk, OTHER)) == "proposal_not_found"
    with registry.using(talk.id, A):
        clock.now += 20 * MINUTE  # its lifetime, 120 minutes, while a request runs
        assert registry.create(B) is WebErrorCode.DEMO_BUSY and code(talk.press(OTHER))  # S17.5
    assert lent(registry, talk.id, A) is NOT_FOUND  # touched as it ended, ended all the same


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
        lifetime=7200.0,
        concurrent_turns=4,
        conversation_turns=20,
        conversation_presses=20,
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


# The press count (O3 S3.8, S3.9; W13 S13.4; log D111, D119, D120), on slice P.


def pending(presses: int = 2) -> tuple[FakeBackend, DemoRegistry, WebConversation]:
    """A conversation whose turn showed `SUMMARY`, so `PID` is pending."""
    backend = FakeBackend([said([SUMMARY])], [DONE])
    registry = demo(factory=lambda: backend, presses=presses)
    talk = created(registry, A)
    with registry.using(talk.id, A):  # a turn needs its requester (log D91)
        assert talk.turn(CustomerText("quiero yerba")).status == 200
    return backend, registry, talk


def pressed(registry: DemoRegistry, talk: WebConversation, proposal: UUID) -> Reply:
    with registry.using(talk.id, A) as found:
        assert found is talk
        return talk.press(proposal)


def test_a_press_past_the_cap_is_rate_limited_and_reaches_no_backend() -> None:  # S3.8
    backend, registry, talk = pending()
    assert [code(pressed(registry, talk, OTHER)) for _ in range(2)] == ["proposal_not_found"] * 2
    third = pressed(registry, talk, PID)  # the pending id: it would confirm and verify
    assert (third.status, code(third), third.envelope.events) == (429, "rate_limited", ())
    assert (backend.pressed, backend.verified) == ([], [])
    assert third.envelope.pending_proposal_id == PID  # nothing changed
    assert code(pressed(registry, talk, PID)) == "rate_limited"  # and it stays refused


def test_a_replayed_press_counts() -> None:  # S3.8: every press counts
    backend, registry, talk = pending()
    first, replay = pressed(registry, talk, PID), pressed(registry, talk, PID)
    assert types(first) == ["OrderConfirmed", "VerdictIssued"] and replay.envelope == first.envelope
    assert code(pressed(registry, talk, PID)) == "rate_limited"
    assert len(backend.pressed) == len(backend.verified) == 1


def test_the_press_cap_is_per_conversation() -> None:
    _, registry, talk = pending(presses=1)
    other = created(registry, B)
    assert code(pressed(registry, talk, OTHER)) == "proposal_not_found"
    with registry.using(other.id, B):
        assert code(other.press(OTHER)) == "proposal_not_found"  # its own count
    assert code(pressed(registry, talk, OTHER)) == "rate_limited"


def test_a_press_runs_with_the_mutex_free_once_counted() -> None:  # the count's hold is short
    backend, registry, talk = pending()
    backend.hold = True
    running = Running(lambda: pressed(registry, talk, PID))
    try:
        assert backend.entered.wait(WAIT)
        assert on_thread(lambda: created(registry, B)).id != talk.id
    finally:
        backend.release.set()
    assert types(running.done()) == ["OrderConfirmed", "VerdictIssued"]


@pytest.mark.parametrize("cancelled", [False, True])
def test_a_demo_press_of_an_id_not_pending_runs_no_verifier(cancelled: bool) -> None:  # S3.9
    backend, registry, talk = pending()
    if cancelled:  # shown, then cancelled on the page: no longer pending (S7.6)
        talk.cancel(PID)
    reply = pressed(registry, talk, PID if cancelled else OTHER)
    expected = "proposal_not_pending" if cancelled else "proposal_not_found"
    assert (code(reply), types(reply)) == (expected, ["SystemNotice"])  # W13 S13.4
    assert (backend.pressed, backend.verified) == ([], [])
    local = InMemoryRegistry(lambda: FakeBackend()).create()  # local mode keeps S13.2
    assert types(local.press(OTHER)) == ["SystemNotice", "VerdictIssued"]
