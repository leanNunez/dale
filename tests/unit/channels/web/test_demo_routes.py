"""The demo request order (design §4 steps 4-9; O2, O3, O5, O7; W11 S11.5; log D78, D86,
D88-D92): the create route parses `StartConversation` (step 4); `using` and `create` ask the
policy port for step 6 and the step-8 counters with the mutex free, in step order, and a refusal
releases what an earlier step took; each turn passes the `admit` hook."""

import inspect
import threading
from typing import Any
from unittest.mock import Mock

import httpx2 as httpx
import pytest
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

from dale.channels.web import app as app_module
from dale.channels.web import routes as routes_module
from dale.channels.web.app import build_api, create_app
from dale.channels.web.conversations import InMemoryRegistry, Reply, WebConversation
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode, message_for
from dale.channels.web.guard import AllowList
from dale.channels.web.registry import DemoRegistry
from dale.channels.web.session import COOKIE, session_hash
from dale.shared.customer_input import CustomerText, Key, KeyPress
from tests.unit.channels.web.fakes import (
    ACCEPTED,
    BODY,
    DONE,
    HELLO,
    KEY,
    NOT_FOUND,
    PEER,
    PID,
    SENT,
    SITE,
    SUMMARY,
    TABLE,
    TOKEN,
    WAIT,
    A,
    B,
    C,
    Factory,
    FakeBackend,
    Policy,
    Running,
    Waiter,
    created,
    demo,
    lent,
    on_thread,
    reset,
    said,
    visitor,
)
from tests.unit.channels.web.fakes import OTHER as ELSE

PAUSED, LIMITED = WebErrorCode.DEMO_PAUSED, WebErrorCode.RATE_LIMITED
OTHER = {**SENT, "cookie": f"{COOKIE}={'B' * 42}A"}  # another session's canonical token


def served(registry: DemoRegistry, sink: Mock | None = None) -> TestClient:
    demo = (NOTICE, KEY, sink, "privacidad@example.com")
    app = create_app(AllowList.loopback(8000), lambda: True, None, registry, *demo)
    return TestClient(app, SITE, client=(PEER, 1), raise_server_exceptions=False)


def start(client: TestClient, body: Any = ACCEPTED) -> httpx.Response:
    return client.post("/v1/conversations", headers=SENT, json=body)


def answer(response: httpx.Response) -> tuple[int, str | None]:
    error = response.json()["error"]
    return response.status_code, None if error is None else error["code"]


def logged(live: int = 1) -> tuple[Policy, Factory, DemoRegistry]:
    """A registry whose policy and builds write one log, so a test reads the step order."""
    policy, factory = Policy(), Factory()

    def build() -> FakeBackend:
        policy.log.append("build")
        return factory()

    return (
        policy,
        factory,
        DemoRegistry(
            build,
            policy,
            live=live,
            idle_ttl=1800.0,
            lifetime=7200.0,
            concurrent_turns=4,
            conversation_turns=20,
            conversation_presses=20,
        ),
    )


@pytest.mark.parametrize("paused", [False, True])
def test_a_create_without_acceptance_is_refused_before_any_step(paused: bool) -> None:  # S7.2
    policy, factory, registry = logged()
    policy.admits = PAUSED if paused else None
    assert answer(start(served(registry), {})) == (403, "notice_not_accepted")
    assert policy.log == [] and factory.built == 0  # no state read, no visitor, no model


@pytest.mark.parametrize("version", [NOTICE.version - 1, NOTICE.version + 1, None])
def test_another_notice_version_is_not_accepted(version: int | None) -> None:  # S7.3
    policy, factory, registry = logged()
    response = start(served(registry), {"notice_version": version})
    assert answer(response) == (403, "notice_not_accepted")
    assert policy.log == [] and factory.built == 0


@pytest.mark.parametrize(
    "body",
    [{**ACCEPTED, "accepted": True}, {"notice_version": str(NOTICE.version)}, {"v": 1}, []],
)
def test_a_create_with_an_unknown_or_loose_field_is_invalid(body: Any) -> None:  # S14.2
    policy, factory, registry = logged()
    assert answer(start(served(registry), body)) == (422, "invalid_request")
    assert policy.log == [] and factory.built == 0


def test_an_accepted_create_runs_steps_6_7_8_then_9() -> None:
    policy, factory, registry = logged()
    response = start(served(registry))
    assert response.status_code == 201 and response.json()["error"] is None
    assert policy.log == ["admit", "count_create", "build"] and factory.built == 1
    assert policy.counted == [Visitor(session_hash(KEY, TOKEN), PEER)]


def test_a_paused_demo_refuses_a_create_before_the_cap() -> None:  # step 6 before 7
    policy, factory, registry = logged()
    created(registry, B)  # the one live slot is taken
    policy.log.clear()
    policy.admits = PAUSED
    assert answer(start(served(registry))) == (503, "demo_paused")
    policy.admits = OSError()  # a store that cannot be read is paused (O5 S5.2)
    assert registry.create(A) is PAUSED
    assert policy.log == ["admit", "admit"] and factory.built == 1


def test_a_full_house_is_busy_and_counts_nothing() -> None:  # step 7 before 8 (DD37)
    policy, factory, registry = logged()
    created(registry, B)
    policy.log.clear()
    assert registry.create(A) is WebErrorCode.DEMO_BUSY
    assert policy.log == ["admit"] and factory.built == 1


@pytest.mark.parametrize("refusal", [LIMITED, OSError()])
def test_a_counter_refusal_builds_nothing_and_releases_the_slot(
    refusal: WebErrorCode | Exception,
) -> None:  # step 8: rate_limited, or demo_paused on a store error (DD37)
    policy, factory, registry = logged(live=2)
    earlier = created(registry, A)
    policy.creates = refusal
    assert registry.create(A) is (LIMITED if refusal is LIMITED else PAUSED)
    assert factory.built == 1 and registry.wait_idle(0)
    assert lent(registry, earlier.id, A) is earlier  # the session keeps its conversation (D80)
    policy.creates = None
    fresh = registry.create(A)  # the refused create freed its slot (a cap of 2)
    assert isinstance(fresh, WebConversation) and lent(registry, earlier.id, A) is NOT_FOUND


class Stopped(BaseException):
    """A failure `_ask` does not turn into `demo_paused`, so it leaves `create` as it is."""


@pytest.mark.parametrize("where", ["count_create", "build"])
def test_a_base_exception_after_the_reservation_releases_the_slot(where: str) -> None:
    policy, factory, registry = logged(live=2)
    earlier = created(registry, A)
    if where == "count_create":
        policy.creates = Stopped()
    else:
        factory.fail = Stopped()
    with pytest.raises(Stopped):
        registry.create(B)
    assert registry.wait_idle(0) and registry.live() == 1  # the slot is free, nothing was lost
    assert lent(registry, earlier.id, A) is earlier
    policy.creates = None
    assert isinstance(registry.create(B), WebConversation)  # the cap of 2 holds a new session


def test_a_rate_limited_body_carries_only_its_code_and_message() -> None:  # S11.5
    policy = Policy()
    policy.creates = LIMITED
    response = start(served(demo(policy=policy)))
    assert response.status_code == 429
    assert response.json() == {
        "v": 1,
        "conversation_id": None,
        "seq": 0,
        "events": [],
        "pending_proposal_id": None,
        "error": {"code": "rate_limited", "message": message_for(LIMITED)},
    }


def test_the_counters_run_with_the_mutex_free_and_the_slot_counted() -> None:
    policy = Policy()
    registry = demo(policy=policy)
    talk = created(registry, B)
    policy.gate, policy.gated, policy.creates = threading.Event(), "count_create", LIMITED
    out: list[object] = []
    thread = threading.Thread(target=lambda: out.append(registry.create(A)), daemon=True)
    thread.start()
    assert policy.entered.wait(WAIT)
    gate, policy.gate = policy.gate, None
    assert on_thread(lambda: lent(registry, talk.id, B)) is talk  # the mutex is free
    registry.begin_drain()
    assert not registry.wait_idle(0)  # its reserved slot is in flight
    waiter = Waiter(registry)
    gate.set()
    thread.join(WAIT)
    assert out == [LIMITED] and waiter.result() is True  # the release notified the waiter


def test_using_answers_step_5_before_the_policy() -> None:  # log D86, D88
    policy = Policy()
    registry = demo(policy=policy)
    ended = created(registry, C)
    reset(registry)
    talk = created(registry, A)
    policy.admits = PAUSED
    assert lent(registry, talk.id, B) is NOT_FOUND
    assert lent(registry, ended.id, C) is WebErrorCode.DEMO_RESET
    policy.log.clear()
    assert lent(registry, talk.id, None) is NOT_FOUND and policy.log == []  # nothing to read
    with registry.using(talk.id, A) as found:
        assert found is PAUSED and registry.wait_idle(0)  # a refusal counts nothing
    policy.admits = OSError()
    assert lent(registry, talk.id, A) is PAUSED
    policy.admits = None
    assert lent(registry, talk.id, A) is talk
    assert policy.log == ["admit", "admit", "admit"]


def test_using_reads_the_policy_with_the_mutex_free() -> None:
    policy = Policy()
    registry = demo(policy=policy)
    talk, other = created(registry, A), created(registry, B)
    policy.gate = threading.Event()
    out: list[object] = []
    thread = threading.Thread(target=lambda: out.append(lent(registry, talk.id, A)), daemon=True)
    thread.start()
    assert policy.entered.wait(WAIT)
    gate, policy.gate = policy.gate, None
    assert on_thread(registry.live) == 2  # the mutex is free while the policy reads
    gate.set()
    thread.join(WAIT)
    assert out == [talk] and lent(registry, other.id, B) is other


def test_a_paused_demo_refuses_a_turn_and_a_press_on_the_route() -> None:  # S5.1, S5.2
    policy = Policy()
    backend = FakeBackend([said([SUMMARY])], [DONE])
    client = served(
        DemoRegistry(
            lambda: backend,
            policy,
            live=10,
            idle_ttl=1800.0,
            lifetime=7200.0,
            concurrent_turns=4,
            conversation_turns=20,
            conversation_presses=20,
        )
    )
    talk = start(client).json()["conversation_id"]
    policy.admits = PAUSED
    for action in ("messages", "confirm", "cancel"):
        url = f"/v1/conversations/{talk}/{action}"
        response = client.post(url, headers=SENT, json=BODY[action])
        assert answer(response) == (503, "demo_paused") and response.json()["events"] == []
    assert backend.said == [] and backend.pressed == []


def test_another_sessions_turn_and_press_are_not_found() -> None:  # S2.2
    backend = FakeBackend([said([SUMMARY])], [DONE])
    client = served(
        DemoRegistry(
            lambda: backend,
            Policy(),
            live=10,
            idle_ttl=1800.0,
            lifetime=7200.0,
            concurrent_turns=4,
            conversation_turns=20,
            conversation_presses=20,
        )
    )
    talk = start(client).json()["conversation_id"]
    for action in ("messages", "confirm", "cancel"):
        url = f"/v1/conversations/{talk}/{action}"
        response = client.post(url, headers=OTHER, json=BODY[action])
        assert answer(response) == (404, "conversation_not_found")
    assert backend.said == [] and backend.pressed == []


def test_only_the_create_route_reads_the_mode_and_none_reads_the_control_state() -> None:
    """S5.4, log D78: the routes hold the registry, and the demo create route the accepted
    version; the control state is behind the registry's policy, which no route can reach."""
    api = build_api(
        lambda: True,
        None,
        DemoRegistry(
            Factory(),
            Policy(),
            live=10,
            idle_ttl=1800.0,
            lifetime=7200.0,
            concurrent_turns=4,
            conversation_turns=20,
            conversation_presses=20,
        ),
        NOTICE,
    )
    routes = [r for r in api.routes if isinstance(r, APIRoute)]
    assert {(m, r.path) for r in routes for m in r.methods or ()} == TABLE
    held = {r.path: set(inspect.getclosurevars(r.endpoint).nonlocals) for r in routes}
    talk = "/v1/conversations/{conversation_id}"
    assert held == {
        "/v1/conversations": {"create", "accepted"},  # `create`: the registry and the sink
        f"{talk}/messages": {"registry", "sink"},  # the transcript sink (O9, log D102)
        f"{talk}/confirm": {"registry", "sink"},
        f"{talk}/cancel": {"registry", "sink"},
        "/v1/contract": {"demo"},
        "/health": {"ready"},
    }
    local = build_api(
        lambda: True,
        None,
        DemoRegistry(
            Factory(),
            Policy(),
            live=10,
            idle_ttl=1800.0,
            lifetime=7200.0,
            concurrent_turns=4,
            conversation_turns=20,
            conversation_presses=20,
        ),
    )
    create = next(r for r in local.routes if isinstance(r, APIRoute) and r.name == "create")
    assert set(inspect.getclosurevars(create.endpoint).nonlocals) == {"registry", "demo", "sink"}
    assert not [m for m in (routes_module, app_module) if "DemoPolicy" in vars(m)]


# The turn `admit` hook (design §4 steps 7 and 8 of a turn; log D78, D82, D91), on slice 9d2.


class Escaped(BaseException):
    """A failure the channel's `step` does not catch, so it leaves `turn` through the hook."""


def turns(
    policy: Policy, held: int = 0, concurrent: int = 4, limit: int = 20
) -> tuple[list[FakeBackend], DemoRegistry]:
    """A registry whose backends script 25 turns and a confirm; the first `held` hold each call
    until released."""
    made: list[FakeBackend] = []

    def build() -> FakeBackend:
        made.append(FakeBackend([said([SUMMARY])] * 25, [DONE]))
        made[-1].hold = len(made) <= held
        return made[-1]

    return made, DemoRegistry(
        build,
        policy,
        live=10,
        idle_ttl=1800.0,
        lifetime=7200.0,
        concurrent_turns=concurrent,
        conversation_turns=limit,
        conversation_presses=20,
    )


def turned(registry: DemoRegistry, talk: WebConversation, who: Visitor) -> Reply:
    with registry.using(talk.id, who) as found:
        assert found is talk
        return talk.turn(CustomerText("quiero yerba"))


def held(registry: DemoRegistry, talk: WebConversation, who: Visitor, b: FakeBackend) -> Running:
    """A turn running on its own thread, held in its backend until `b.release` is set."""
    request = Running(lambda: turned(registry, talk, who))
    assert b.entered.wait(WAIT)
    return request


def refused(reply: Reply) -> tuple[int, str | None]:
    error = reply.envelope.error
    assert reply.envelope.events == ()  # a refusal shows nothing
    return reply.status, None if error is None else error.code


def test_a_21st_customer_turn_is_rate_limited_and_the_model_is_not_called() -> None:  # S3.2
    policy = Policy()
    made, registry = turns(policy)
    talk = created(registry, A)
    assert [turned(registry, talk, A).status for _ in range(20)] == [200] * 20
    policy.log.clear()
    assert refused(turned(registry, talk, A)) == (429, "rate_limited")  # never turn_failed
    assert len(made[0].said) == 20 and "count_turn" not in policy.log  # step 7 before 8


class IpTurns(Policy):
    """A counter of the day's turns by client address, as the adapter of slice 10 will keep."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit, self.by_ip = limit, dict[str, int]()

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        super().count_turn(visitor)
        seen = self.by_ip.get(visitor.client_ip, 0)
        if seen >= self.limit:
            return LIMITED
        self.by_ip[visitor.client_ip] = seen + 1
        return None


def test_the_turn_counter_keys_the_requesting_address_across_sessions() -> None:  # O3 S3.3, D91
    policy = IpTurns(limit=4)
    _, registry = turns(policy)
    creators = ["198.51.100.1", "198.51.100.2", "198.51.100.3"]
    people = [visitor(n, ip) for n, ip in enumerate(creators, start=1)]
    talks = [created(registry, who) for who in people]
    turner = [Visitor(who.session_hash, "203.0.113.7") for who in people]  # all turn from here
    codes = [
        "ok" if r.envelope.error is None else refused(r)[1]
        for t, w in zip(talks, turner, strict=True)
        for r in [turned(registry, t, w), turned(registry, t, w)]
    ]
    assert codes == ["ok"] * 4 + ["rate_limited"] * 2  # the 5th turn of the address, any session
    assert {v.client_ip for v in policy.turned} == {"203.0.113.7"}
    assert policy.by_ip == {"203.0.113.7": 4}  # no turn counted against a creator's address


def test_an_owner_turning_from_a_new_address_counts_against_the_new_address() -> None:  # D91
    policy = IpTurns(limit=1)
    _, registry = turns(policy)
    talk = created(registry, A)
    moved = Visitor(A.session_hash, "198.51.100.1")  # the same session from another address
    assert turned(registry, talk, A).status == 200
    assert turned(registry, talk, moved).status == 200  # a fresh address, a fresh count
    assert refused(turned(registry, talk, moved)) == (429, "rate_limited")
    assert policy.by_ip == {A.client_ip: 1, "198.51.100.1": 1}


def test_a_turn_with_no_requester_is_paused_and_counts_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:  # fail closed (log D89, D91): cannot happen through the routes
    policy = Policy()
    made, registry = turns(policy)
    talk = created(registry, A)
    reply = talk.turn(CustomerText("quiero yerba"))  # outside `using`
    assert refused(reply) == (503, "demo_paused") and made[0].said == []
    assert policy.turned == [] and "no requester" in caplog.text


def test_a_fifth_concurrent_turn_is_busy_and_a_freed_slot_admits_again() -> None:  # S3.4
    policy = Policy()
    made, registry = turns(policy, held=4)
    people = [visitor(n) for n in range(5)]
    talks = [created(registry, who) for who in people]
    running = [held(registry, t, w, b) for t, w, b in zip(talks, people, made[:4], strict=False)]
    policy.log.clear()
    late = on_thread(lambda: turned(registry, talks[4], people[4]))  # never waits for a slot
    assert refused(late) == (503, "demo_busy") and made[4].said == []
    assert "count_turn" not in policy.log
    for backend in made[:4]:
        backend.release.set()
    assert [request.done().status for request in running] == [200] * 4
    assert turned(registry, talks[4], people[4]).status == 200


def test_a_locked_conversation_is_busy_and_takes_nothing_also_at_its_limit() -> None:
    policy = Policy()
    made, registry = turns(policy, held=1, concurrent=2, limit=2)
    talk, other = created(registry, A), created(registry, B)
    for _ in range(2):  # the second running turn is the last one the limit allows
        made[0].entered.clear()
        made[0].release.clear()
        first = held(registry, talk, A, made[0])  # it holds the lock and one slot
        assert refused(turned(registry, talk, A)) == (409, "conversation_busy")  # never 429
        assert turned(registry, other, B).status == 200  # the busy turn took no slot
        made[0].release.set()
        assert first.done().status == 200
    assert policy.turned == [A, B, A, B]  # the busy turns reached no counter
    assert refused(turned(registry, talk, A)) == (429, "rate_limited")


@pytest.mark.parametrize(
    ("answer", "expected"), [(LIMITED, (429, "rate_limited")), (OSError(), (503, "demo_paused"))]
)
def test_a_counter_refusal_is_the_answer_frees_the_slot_and_keeps_the_count(
    answer: WebErrorCode | Exception, expected: tuple[int, str]
) -> None:  # step 8 of a turn (DD37, O3 S3.5)
    policy = Policy()
    made, registry = turns(policy, concurrent=1, limit=1)
    talk = created(registry, A)
    policy.turns = answer
    assert refused(turned(registry, talk, A)) == expected and made[0].said == []
    policy.turns = None
    assert turned(registry, talk, A).status == 200  # the one slot is free, the count still 0
    assert refused(turned(registry, talk, A)) == (429, "rate_limited")


@pytest.mark.parametrize("failure", [RuntimeError("down"), Escaped()])
def test_the_turn_slot_is_released_when_the_backend_raises(failure: BaseException) -> None:
    policy = Policy()
    made, registry = turns(policy, concurrent=1)
    talk = created(registry, A)
    made[0].turns[0] = failure
    if isinstance(failure, Escaped):
        with pytest.raises(Escaped):
            turned(registry, talk, A)
    else:
        assert refused(turned(registry, talk, A)) == (500, "turn_failed")
    assert turned(registry, talk, A).status == 200  # the one slot is free again


def test_a_press_has_no_hook() -> None:  # O5: steps 7 and 8 are the turn's
    policy = Policy()
    made, registry = turns(policy, held=1, concurrent=1, limit=1)
    other, talk = created(registry, B), created(registry, A)
    assert turned(registry, talk, A).status == 200  # PID pending, and the turn limit reached
    running = held(registry, other, B, made[0])  # the one turn slot is taken
    policy.log.clear()
    with registry.using(talk.id, A) as found:
        assert isinstance(found, WebConversation)
        press = found.press(PID)
    assert press.status == 200 and made[1].pressed == [KeyPress(Key.DALE, PID)]
    assert policy.log == ["admit"]  # step 6 only
    made[0].release.set()
    assert running.done().status == 200


def test_a_local_conversation_has_no_hook() -> None:  # log D78: local mode is unchanged
    backend = FakeBackend([said([HELLO])] * 21)
    talk = InMemoryRegistry(lambda: backend).create()
    assert [talk.turn(CustomerText("hola")).status for _ in range(21)] == [200] * 21


def sunk(
    policy: Policy, held: int = 0, concurrent: int = 4, limit: int = 20
) -> tuple[list[FakeBackend], Mock, TestClient, str]:
    made, registry = turns(policy, held, concurrent, limit)
    sink = Mock()
    client = served(registry, sink)
    conversation = start(client).json()["conversation_id"]
    return made, sink, client, f"/v1/conversations/{conversation}/messages"


def written(sink: Mock) -> list[tuple[str | None, list[str], str | None]]:
    found = [call.args[1:3] for call in sink.replied.call_args_list]
    return [(t, [e.type for e in r.events], r.error and r.error.code.value) for t, r in found]


def say(client: TestClient, path: str) -> tuple[int, str | None]:
    return answer(client.post(path, headers=SENT, json={"text": "quiero yerba"}))


@pytest.mark.parametrize(
    ("limit", "concurrent", "by_ip", "code"),
    [
        (0, 4, None, "rate_limited"),
        (20, 4, LIMITED, "rate_limited"),
        (20, 0, None, "demo_busy"),
        (20, 4, OSError(), "demo_paused"),  # O9 S9.8 (log D111)
    ],
)
def test_a_turn_the_registry_refuses_leaves_no_transcript_row(
    limit: int, concurrent: int, by_ip: WebErrorCode | Exception | None, code: str
) -> None:  # the turn limit, the address limit, no free slot, a counter store error (log D102)
    policy = Policy()
    policy.turns = by_ip
    _, sink, client, path = sunk(policy, 0, concurrent, limit)
    assert say(client, path)[1] == code
    sink.replied.assert_not_called()


def test_a_turn_on_a_busy_conversation_leaves_no_row_and_the_running_turn_does() -> None:
    made, sink, client, path = sunk(Policy(), held=1)
    first = threading.Thread(target=say, args=(client, path), daemon=True)
    first.start()
    assert made[0].entered.wait(WAIT)
    assert say(client, path) == (409, "conversation_busy")
    sink.replied.assert_not_called()
    made[0].release.set()
    first.join(WAIT)
    assert written(sink) == [("quiero yerba", ["ProposalSummary"], None)]  # once, text and reply


def test_an_exception_that_escapes_the_turn_leaves_the_text_and_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: WebConversation, said: CustomerText) -> Reply:
        raise RuntimeError("quiero yerba")  # a bug past `step`, its message quoting the customer

    monkeypatch.setattr(WebConversation, "turn", broken)
    _, sink, client, path = sunk(Policy())
    assert say(client, path) == (500, "internal_error")
    assert written(sink) == [("quiero yerba", [], "internal_error")]  # the code, not the text


def test_a_press_past_the_cap_answers_429_runs_nothing_and_writes_no_row() -> None:  # S3.8
    backend, sink = FakeBackend([said([SUMMARY])], [DONE]), Mock()
    registry = DemoRegistry(
        lambda: backend,
        Policy(),
        live=10,
        idle_ttl=1800.0,
        lifetime=7200.0,
        concurrent_turns=4,
        conversation_turns=20,
        conversation_presses=2,
    )
    client = served(registry, sink)
    talk = f"/v1/conversations/{start(client).json()['conversation_id']}"
    assert client.post(f"{talk}/messages", headers=SENT, json=BODY["messages"]).status_code == 200
    unknown = {"proposal_id": str(ELSE)}
    sent = [client.post(f"{talk}/confirm", headers=SENT, json=b) for b in (unknown, unknown)]
    third = client.post(f"{talk}/confirm", headers=SENT, json=BODY["confirm"])  # the pending id
    assert [answer(r)[1] for r in sent] == ["proposal_not_found"] * 2
    assert answer(third) == (429, "rate_limited") and third.json()["events"] == []
    assert (backend.pressed, backend.verified) == ([], [])  # no confirm, no verifier (W13)
    assert [(t, e) for t, e, _ in written(sink)] == [("hola", ["ProposalSummary"])] + [
        (None, ["SystemNotice"])
    ] * 2  # the turn and the two presses; the refused one writes nothing (D102)
