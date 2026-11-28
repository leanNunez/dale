"""The web channel's test fakes, shared by its test modules (R2.2, log D116): the scripted
backend, the registry's policy and factory, the visitors, the request helpers and the bounds
every wait in these tests uses."""

import threading
from collections.abc import Callable, Sequence
from datetime import date
from uuid import UUID, uuid4

from dale.brain.application.take_turn import ToolCallTrace, TurnResult
from dale.channels.web.contract import VerdictIssued
from dale.channels.web.conversations import Reply, WebConversation
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import NO_HOOKS, DemoRegistry, Hooks
from dale.channels.web.session import COOKIE
from dale.shared.customer_input import CustomerText, KeyPress
from dale.shared.ids import OrderId, ProposalId
from dale.shared.money import Money
from dale.shared.shown_events import AssistantText, OrderConfirmed, ProposalSummary, ShownEvent
from tests.support.clocks import Clock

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


ACCEPTED = {"notice_version": NOTICE.version}  # the demo create's body; local mode ignores it
BODY = {"messages": {"text": "hola"}, "confirm": {"proposal_id": str(PID)}}
BODY["cancel"] = BODY["confirm"]
SITE, PEER, KEY, TOKEN = "http://127.0.0.1:8000", "192.0.2.10", b"k" * 32, "A" * 43
SENT = {"origin": SITE, "content-type": "application/json", "cookie": f"{COOKIE}={TOKEN}"}


MINUTE = 60.0
NOT_FOUND = WebErrorCode.CONVERSATION_NOT_FOUND


def visitor(n: int, ip: str = "203.0.113.7") -> Visitor:
    return Visitor(n.to_bytes(32, "big"), ip)


A, B, C = visitor(1), visitor(2), visitor(3)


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
    factory: Callable[[], FakeBackend] | None = None,
    policy: Policy | None = None,
    hooks: Hooks = NO_HOOKS,
    presses: int = 20,
) -> DemoRegistry:
    return DemoRegistry(
        factory or Factory(),
        policy or Policy(),
        clock=clock or Clock(),
        live=live,
        idle_ttl=1800.0,
        lifetime=7200.0,
        concurrent_turns=4,
        conversation_turns=20,
        conversation_presses=presses,
        hooks=hooks,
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


LONG = 60.0  # a `wait_idle` bound no passing test reaches: a missed notify fails at `WAIT`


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


TALK = "/v1/conversations/{conversation_id}"
TABLE = {
    ("POST", "/v1/conversations"),
    ("POST", f"{TALK}/messages"),
    ("POST", f"{TALK}/confirm"),
    ("POST", f"{TALK}/cancel"),
    ("GET", "/v1/contract"),
    ("HEAD", "/v1/contract"),
    ("GET", "/health"),
    ("HEAD", "/health"),
}
