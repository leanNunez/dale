"""The web channel's test fakes shared by its test modules (R2.2, log D116): the demo
registry's policy and factory, the visitors, the helpers that build and lend conversations, the
waiter on `wait_idle` and the route table."""

import threading
from collections.abc import Callable
from uuid import UUID

from dale.channels.web.conversations import WebConversation
from dale.channels.web.demo import Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import NO_HOOKS, DemoRegistry, Hooks
from tests.support.clocks import Clock
from tests.unit.channels.web.test_conversations import WAIT, FakeBackend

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
    factory: Factory | None = None,
    policy: Policy | None = None,
    hooks: Hooks = NO_HOOKS,
) -> DemoRegistry:
    return DemoRegistry(
        factory or Factory(),
        policy or Policy(),
        clock=clock or Clock(),
        live=live,
        idle_ttl=1800.0,
        concurrent_turns=4,
        conversation_turns=20,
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
