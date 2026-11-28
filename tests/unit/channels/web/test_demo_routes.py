"""The demo request order in the registry (design §4 steps 5-9; O2, O3, O5; W11 S11.5; log D78,
D86, D88-D90): `using` and `create` ask the policy port for step 6 and the step-8 counters with
the mutex free, in step order, and a refusal releases what an earlier step took."""

import threading

import httpx2 as httpx
import pytest
from starlette.testclient import TestClient

from dale.channels.web.app import create_app
from dale.channels.web.conversations import WebConversation
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode, message_for
from dale.channels.web.guard import AllowList
from dale.channels.web.registry import DemoRegistry
from dale.channels.web.session import COOKIE, session_hash
from tests.unit.channels.web.test_conversations import (
    BODY,
    DONE,
    KEY,
    PEER,
    SENT,
    SITE,
    SUMMARY,
    TOKEN,
    WAIT,
    FakeBackend,
    said,
)
from tests.unit.channels.web.test_demo_drain import Waiter
from tests.unit.channels.web.test_demo_registry import (
    NOT_FOUND,
    A,
    B,
    C,
    Factory,
    Policy,
    created,
    demo,
    lent,
    on_thread,
    reset,
)

PAUSED, LIMITED = WebErrorCode.DEMO_PAUSED, WebErrorCode.RATE_LIMITED
ACCEPTED = {"notice_version": NOTICE.version}
OTHER = {**SENT, "cookie": f"{COOKIE}={'B' * 42}A"}  # another session's canonical token


def served(registry: DemoRegistry) -> TestClient:
    app = create_app(AllowList.loopback(8000), lambda: True, None, registry, NOTICE, KEY)
    return TestClient(app, SITE, client=(PEER, 1), raise_server_exceptions=False)


def start(client: TestClient) -> httpx.Response:
    return client.post("/v1/conversations", headers=SENT, json=ACCEPTED)


def answer(response: httpx.Response) -> tuple[int, str | None]:
    error = response.json()["error"]
    return response.status_code, None if error is None else error["code"]


def logged(live: int = 1) -> tuple[Policy, Factory, DemoRegistry]:
    """A registry whose policy and builds write one log, so a test reads the step order."""
    policy, factory = Policy(), Factory()

    def build() -> FakeBackend:
        policy.log.append("build")
        return factory()

    return policy, factory, DemoRegistry(build, policy, live=live)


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
    client = served(DemoRegistry(lambda: backend, policy))
    talk = start(client).json()["conversation_id"]
    policy.admits = PAUSED
    for action in ("messages", "confirm", "cancel"):
        url = f"/v1/conversations/{talk}/{action}"
        response = client.post(url, headers=SENT, json=BODY[action])
        assert answer(response) == (503, "demo_paused") and response.json()["events"] == []
    assert backend.said == [] and backend.pressed == []


def test_another_sessions_turn_and_press_are_not_found() -> None:  # S2.2
    backend = FakeBackend([said([SUMMARY])], [DONE])
    client = served(DemoRegistry(lambda: backend, Policy()))
    talk = start(client).json()["conversation_id"]
    for action in ("messages", "confirm", "cancel"):
        url = f"/v1/conversations/{talk}/{action}"
        response = client.post(url, headers=OTHER, json=BODY[action])
        assert answer(response) == (404, "conversation_not_found")
    assert backend.said == [] and backend.pressed == []
