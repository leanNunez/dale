"""Web conversation state: the registry port, the conversation lock, the seq counter and the
verify step (D16, W3, W12, W13, W17)."""

import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from typing import Any, ClassVar
from uuid import UUID, uuid4

import pytest
from starlette.testclient import TestClient

from dale.brain.application.take_turn import ToolCallTrace, TurnResult
from dale.channels.web.app import create_app
from dale.channels.web.contract import ResponseEnvelope, VerdictIssued
from dale.channels.web.conversations import (
    Code,
    ConversationRegistry,
    InMemoryRegistry,
    Reply,
    WebBackend,
    WebConversation,
)
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.guard import AllowList
from dale.channels.web.session import COOKIE, session_hash
from dale.shared.customer_input import CustomerText, KeyPress
from dale.shared.errors import HTTP_STATUS, ErrorCode
from dale.shared.ids import OrderId, ProposalId
from dale.shared.money import Money
from dale.shared.shown_events import AssistantText, OrderConfirmed, ProposalSummary, ShownEvent

WAIT = 5.0  # seconds: the bound on every wait in these tests; none is reached when they pass
PID, OTHER = ProposalId(UUID(int=1)), ProposalId(UUID(int=2))
SUMMARY = ProposalSummary(PID, (), Money(4_900_000), date(2026, 11, 20))
NEWER = ProposalSummary(OTHER, (), Money(5_000_000), date(2026, 11, 20))
DONE = OrderConfirmed(OrderId(UUID(int=9)), PID, (), Money(4_900_000), SUMMARY.delivery_date, "Ok")
HELLO = AssistantText("Hola")
TRACE = ToolCallTrace("check_prices", '{"product":"yerba"}', True, None)
type Step[T] = T | BaseException


def said(shown: Sequence[ShownEvent], *trace: ToolCallTrace) -> TurnResult:
    return TurnResult(tuple(shown), None, (), trace)


def verdict(subject: UUID | None) -> VerdictIssued:
    return VerdictIssued(
        subject_proposal_id=subject,
        verdict="nothing_confirmed",
        reason="",
        false_confirmations=0,
        unexpected_writes=0,
        findings=(),
        stored_orders=(),
    )


class FakeBackend:
    """Scripted turns, confirms and verdicts. With `hold` set, each call signals `entered` and
    waits for `release`, so a test can act while a request is running."""

    def __init__(
        self,
        turns: Sequence[Step[TurnResult]] = (),
        confirms: Sequence[Step[ShownEvent]] = (),
        verdicts: Callable[[UUID | None], VerdictIssued] = verdict,
    ) -> None:
        self.turns, self.confirms, self.verdicts = list(turns), list(confirms), verdicts
        self.said: list[CustomerText] = []
        self.pressed: list[KeyPress] = []
        self.verified: list[tuple[tuple[ShownEvent, ...], UUID | None]] = []
        self.hold, self.entered, self.release = False, threading.Event(), threading.Event()
        self.brain_conversation_id = uuid4()

    def _wait(self) -> None:
        if self.hold:
            self.entered.set()
            assert self.release.wait(WAIT)

    def take_turn(self, said: CustomerText) -> TurnResult:
        self.said.append(said)
        self._wait()
        if isinstance(result := self.turns.pop(0), BaseException):
            raise result
        return result

    def confirm(self, press: KeyPress) -> ShownEvent:
        self.pressed.append(press)
        self._wait()
        if isinstance(outcome := self.confirms.pop(0), BaseException):
            raise outcome
        return outcome

    def verify(self, shown: Sequence[ShownEvent], subject: UUID | None) -> VerdictIssued:
        self.verified.append((tuple(shown), subject))
        return self.verdicts(subject)


class Running:
    """A request on its own thread, with a bounded join."""

    def __init__(self, run: Callable[[], Reply]) -> None:
        self.reply: Reply | None = None
        self._thread = threading.Thread(target=self._run, args=(run,), daemon=True)
        self._thread.start()

    def _run(self, run: Callable[[], Reply]) -> None:
        self.reply = run()

    def done(self) -> Reply:
        self._thread.join(WAIT)
        assert not self._thread.is_alive() and self.reply is not None
        return self.reply


def code(reply: Reply) -> str | None:
    return None if reply.envelope.error is None else reply.envelope.error.code


def types(reply: Reply) -> list[str]:
    return [e.type for e in reply.envelope.events]


def conversation(backend: FakeBackend) -> WebConversation:
    return WebConversation(UUID(int=100), backend)


def test_an_overlapping_turn_is_busy_and_the_first_completes() -> None:  # S12.1
    backend = FakeBackend([said([HELLO]), said([HELLO])])
    talk = conversation(backend)
    backend.hold = True
    first = Running(lambda: talk.turn(CustomerText("hola")))
    assert backend.entered.wait(WAIT)

    second = talk.turn(CustomerText("¿y?"))

    assert (second.status, code(second), second.envelope.events) == (409, "conversation_busy", ())
    backend.release.set()
    assert (first.done().status, types(first.done())) == (200, ["AssistantText"])
    assert [s.text for s in backend.said] == ["hola"]


@pytest.mark.parametrize("failure", [RuntimeError("boom"), KeyboardInterrupt()])
def test_the_lock_is_released_after_a_turn_raises(failure: BaseException) -> None:  # S12.2
    backend = FakeBackend([failure, said([HELLO])])
    talk = conversation(backend)

    failed = talk.turn(CustomerText("hola"))
    after = talk.turn(CustomerText("hola"))

    assert (failed.status, code(failed), failed.envelope.events) == (500, "turn_failed", ())
    assert (after.status, types(after)) == (200, ["AssistantText"])


def test_a_failed_turn_keeps_its_events_and_the_catalog_status() -> None:
    notice = TurnResult((HELLO,), ErrorCode.MODEL_UNAVAILABLE, ())
    reply = conversation(FakeBackend([notice])).turn(CustomerText("hola"))

    assert (reply.status, code(reply)) == (
        HTTP_STATUS[ErrorCode.MODEL_UNAVAILABLE],
        "model_unavailable",
    )
    assert types(reply) == ["AssistantText"]


def test_two_conversations_do_not_block_each_other() -> None:  # S12.3, B65
    """A new conversation retires the earlier one, whose running turn still finishes."""
    slow, quick = FakeBackend([said([HELLO])]), FakeBackend([said([HELLO])])
    registry = InMemoryRegistry(iter([slow, quick]).__next__)
    a = registry.create()
    slow.hold = True
    running = Running(lambda: a.turn(CustomerText("hola")))
    assert slow.entered.wait(WAIT)
    b = registry.create()

    assert b.turn(CustomerText("hola")).status == 200
    slow.release.set()
    assert running.done().status == 200
    assert (registry.get(a.id), registry.get(b.id)) == (None, b) and a.id != b.id


class DictRegistry:
    """A test registry implementing the port: what v0.3 swaps in (S17.1)."""

    def __init__(self, backend: WebBackend) -> None:
        self.backend, self.made = backend, dict[UUID, WebConversation]()

    def create(self, visitor: Visitor | None = None) -> WebConversation:
        made = WebConversation(UUID(int=len(self.made) + 1), self.backend)
        self.made[made.id] = made
        return made

    def get(self, conversation_id: UUID) -> WebConversation | None:
        return self.made.get(conversation_id)

    @contextmanager
    def using(
        self, conversation_id: UUID, visitor: Visitor | None = None
    ) -> Iterator[WebConversation | Code]:
        yield self.made.get(conversation_id, WebErrorCode.CONVERSATION_NOT_FOUND)


def _talk(registry: ConversationRegistry) -> Reply | None:
    created = registry.create()
    assert isinstance(created, WebConversation)
    with registry.using(created.id) as found:
        return found.turn(CustomerText("hola")) if isinstance(found, WebConversation) else None


@pytest.mark.parametrize("swap", [False, True])
def test_any_registry_implementing_the_port_works_unchanged(swap: bool) -> None:  # S17.1
    backend = FakeBackend([said([HELLO])])
    registry: DictRegistry | InMemoryRegistry = (
        DictRegistry(backend) if swap else InMemoryRegistry(lambda: backend)
    )

    reply = _talk(registry)

    assert reply is not None and reply.status == 200
    assert registry.get(UUID(int=999)) is None


def test_with_no_visitor_a_registry_yields_the_conversation_or_not_found() -> None:  # S17.6
    """The v0.3 port in local mode: the visitor is `None` and v0.2's rule holds (B65, DD43)."""
    registry = InMemoryRegistry(FakeBackend)
    first = registry.create(visitor=None)
    with registry.using(first.id, None) as found, registry.using(UUID(int=999)) as unknown:
        assert (found, unknown) == (first, WebErrorCode.CONVERSATION_NOT_FOUND)

    second = registry.create()

    with registry.using(first.id, None) as retired, registry.using(second.id, None) as live:
        assert (retired, live) == (WebErrorCode.CONVERSATION_NOT_FOUND, second)


class LendingRegistry:
    """A test registry implementing the v0.3 port (S17.1): it logs the visitor of each call and
    when each lent conversation comes back, and answers `refused` when it is set."""

    def __init__(self) -> None:
        self.made: dict[UUID, WebConversation] = {}
        self.log: list[tuple[str, Visitor | None, int]] = []
        self.backends: list[FakeBackend] = []
        self.refused: Code | None = None

    def create(self, visitor: Visitor | None = None) -> WebConversation | Code:
        self.log.append(("create", visitor, self.ran()))
        if self.refused is not None:
            return self.refused
        self.backends.append(FakeBackend([said([HELLO])]))
        made = WebConversation(UUID(int=len(self.made) + 1), self.backends[-1])
        self.made[made.id] = made
        return made

    @contextmanager
    def using(
        self, conversation_id: UUID, visitor: Visitor | None = None
    ) -> Iterator[WebConversation | Code]:
        self.log.append(("using", visitor, self.ran()))
        found = self.made.get(conversation_id, WebErrorCode.CONVERSATION_NOT_FOUND)
        try:
            yield found if self.refused is None else self.refused
        finally:
            self.log.append(("returned", visitor, self.ran()))

    def ran(self) -> int:
        return sum(len(b.said) + len(b.pressed) for b in self.backends)


ACCEPTED = {"notice_version": NOTICE.version}  # the demo create's body; local mode ignores it
BODY = {"messages": {"text": "hola"}, "confirm": {"proposal_id": str(PID)}}
BODY["cancel"] = BODY["confirm"]
SITE, PEER, KEY, TOKEN = "http://127.0.0.1:8000", "192.0.2.10", b"k" * 32, "A" * 43
SENT = {"origin": SITE, "content-type": "application/json", "cookie": f"{COOKIE}={TOKEN}"}


def lent_host(registry: LendingRegistry, demo: bool) -> TestClient:
    modes = (NOTICE, KEY) if demo else ()
    app = create_app(AllowList.loopback(8000), lambda: True, None, registry, *modes)
    return TestClient(app, SITE, client=(PEER, 1), raise_server_exceptions=False)


@pytest.mark.parametrize("demo", [False, True])
def test_a_registry_implementing_the_port_runs_the_host_unchanged(demo: bool) -> None:  # S17.1
    """Routes pass the session layer's visitor (`None` in local mode, which has no layer), and a
    turn runs while its conversation is lent, so the registry can count it in flight (DD43)."""
    registry = LendingRegistry()
    client = lent_host(registry, demo)

    created = client.post("/v1/conversations", headers=SENT, json=ACCEPTED)
    talk = created.json()["conversation_id"]
    turn = client.post(f"/v1/conversations/{talk}/messages", headers=SENT, json={"text": "hola"})

    assert (created.status_code, turn.status_code) == (201, 200)
    who = Visitor(session_hash(KEY, TOKEN), PEER) if demo else None
    assert registry.log == [("create", who, 0), ("using", who, 0), ("returned", who, 1)]


class SpyEnvelope(ResponseEnvelope):
    """An envelope that records the moment it is serialized."""

    log: ClassVar[list[str]] = []

    def model_dump_json(self, **options: Any) -> str:
        self.log.append("serialized")
        return super().model_dump_json(**options)


class SpyConversation(WebConversation):
    def turn(self, said: CustomerText) -> Reply:
        body = SpyEnvelope(
            conversation_id=self.id, seq=0, events=(), pending_proposal_id=None, error=None
        )
        return Reply(body, 200)


class SpyRegistry(LendingRegistry):
    """Lends a `SpyConversation` and records when the lending ends."""

    def create(self, visitor: Visitor | None = None) -> WebConversation | Code:
        made = SpyConversation(UUID(int=1), FakeBackend([]))
        self.made[made.id] = made
        return made

    @contextmanager
    def using(
        self, conversation_id: UUID, visitor: Visitor | None = None
    ) -> Iterator[WebConversation | Code]:
        with super().using(conversation_id, visitor) as found:
            yield found
        SpyEnvelope.log.append("exited")


def test_the_reply_is_serialized_before_the_lending_ends() -> None:  # DD43, log D76
    """A registry counting a request in flight must count it until the reply is built."""
    registry = SpyRegistry()
    talk = registry.create()
    assert isinstance(talk, WebConversation)
    SpyEnvelope.log.clear()

    response = lent_host(registry, demo=False).post(
        f"/v1/conversations/{talk.id}/messages", headers=SENT, json={"text": "hola"}
    )

    assert response.status_code == 200
    assert SpyEnvelope.log == ["serialized", "exited"]


@pytest.mark.parametrize("refused", [WebErrorCode.DEMO_BUSY, WebErrorCode.DEMO_RESET])
@pytest.mark.parametrize("action", ["messages", "confirm", "cancel"])
def test_a_code_from_the_registry_is_the_answer_and_runs_nothing(
    refused: WebErrorCode, action: str
) -> None:
    registry = LendingRegistry()
    client = lent_host(registry, demo=True)
    talk = client.post("/v1/conversations", headers=SENT, json=ACCEPTED).json()["conversation_id"]
    registry.refused = refused

    responses = [
        client.post("/v1/conversations", headers=SENT, json=ACCEPTED),
        client.post(f"/v1/conversations/{talk}/{action}", headers=SENT, json=BODY[action]),
    ]

    for response in responses:
        assert response.status_code == {"demo_busy": 503, "demo_reset": 410}[refused]
        assert response.json()["error"]["code"] == refused and response.json()["events"] == []
    assert registry.ran() == 0 and len(registry.made) == 1


def test_seq_increases_by_one_per_event_from_one() -> None:  # W3, S3.2
    backend = FakeBackend([said([HELLO, SUMMARY], TRACE, TRACE), RuntimeError(), said([HELLO])])
    talk = conversation(backend)

    first = talk.turn(CustomerText("quiero yerba"))
    failed = talk.turn(CustomerText("¿y?"))
    last = talk.turn(CustomerText("¿y?"))

    assert [e.seq for e in first.envelope.events] == [1, 2, 3, 4]
    assert types(first) == ["ToolCalled", "ToolCalled", "AssistantText", "ProposalSummary"]
    assert (first.envelope.seq, first.envelope.pending_proposal_id) == (4, PID)
    assert (failed.envelope.seq, failed.envelope.pending_proposal_id) == (4, PID)  # kept
    assert [e.seq for e in last.envelope.events] == [5] and last.envelope.seq == 5
    assert {e.conversation_id for e in first.envelope.events} == {talk.id}


def test_a_busy_reply_reports_the_last_finished_request() -> None:
    backend = FakeBackend([said([SUMMARY]), said([HELLO, NEWER])])
    talk = conversation(backend)
    talk.turn(CustomerText("quiero yerba"))
    backend.hold = True
    running = Running(lambda: talk.turn(CustomerText("mejor otra")))
    assert backend.entered.wait(WAIT)

    busy = talk.turn(CustomerText("¿y?"))

    assert (busy.envelope.seq, busy.envelope.pending_proposal_id) == (1, PID)
    backend.release.set()
    assert running.done().envelope.pending_proposal_id == OTHER


def test_a_turn_that_shows_a_confirmation_is_verified() -> None:  # W13
    backend = FakeBackend([said([DONE], TRACE)])
    reply = conversation(backend).turn(CustomerText("¿quedó?"))

    assert types(reply) == ["ToolCalled", "OrderConfirmed", "VerdictIssued"]
    assert backend.verified == [((DONE,), PID)]  # only shown events reach the verifier (S3.3)


def test_a_turn_with_no_confirmation_is_not_verified() -> None:
    backend = FakeBackend([said([HELLO, SUMMARY])])
    conversation(backend).turn(CustomerText("quiero yerba"))
    assert backend.verified == []


@pytest.mark.parametrize("failure", [RuntimeError("crash"), TimeoutError()])
def test_a_failed_verifier_is_unverifiable_never_verified(failure: Exception) -> None:  # S13.3
    def broken(subject: UUID | None) -> Any:
        raise failure

    reply = conversation(FakeBackend([said([DONE])], verdicts=broken)).turn(CustomerText("¿y?"))

    shown = reply.envelope.events[-1].data
    assert isinstance(shown, VerdictIssued)
    assert (shown.verdict, shown.reason, shown.subject_proposal_id) == (
        "unverifiable",
        "verifier_error",
        PID,
    )
    assert (shown.findings, shown.stored_orders) == ((), ())


def test_a_verifier_timeout_stays_unverifiable() -> None:  # S13.3: the runner's own timeout
    def timed_out(subject: UUID | None) -> VerdictIssued:
        return verdict(subject).model_copy(update={"verdict": "unverifiable", "reason": "timeout"})

    reply = conversation(FakeBackend([said([DONE])], verdicts=timed_out)).turn(CustomerText("¿y?"))

    shown = reply.envelope.events[-1].data
    assert isinstance(shown, VerdictIssued) and (shown.verdict, shown.reason) == (
        "unverifiable",
        "timeout",
    )
