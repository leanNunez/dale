"""The demo wiring's own pieces (O4, O5, S4.8, S14.5; log D89, D93, D94): the gate reads the kill
switch before the ledger on every attempt, the step-6 policy caches its answer for about 1 s on
a monotonic clock and fails closed, the step-8 adapter turns a refusal of the daily counters into
`rate_limited` and lets a store error raise, the startup checks name what is wrong, and a visitor
that cannot be created builds nothing."""

import threading
from collections.abc import Callable
from dataclasses import replace
from unittest.mock import Mock
from uuid import UUID

import pytest

from dale.apps import web_demo
from dale.apps.demo import settings as demo_settings
from dale.apps.demo.prices import PRICES
from dale.apps.demo.spend import cost_micros
from dale.brain.application.model_port import (
    MODEL_SETTINGS,
    AttemptTicket,
    ModelRequest,
    ModelSettings,
    Usage,
)
from dale.brain.application.take_turn import TurnResult
from dale.channels.web.conversations import PRESS_WAIT, BackendUnavailableError, WebConversation
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.erp_sim.public import SessionCustomer
from dale.shared.customer_input import CustomerText
from dale.shared.errors import ErrorCode, Failure, Result
from tests.support.clocks import Clock
from tests.unit.apps.demo.test_settings import REQUIRED
from tests.unit.channels.web.fakes import HELLO, FakeBackend

PAUSED = WebErrorCode.DEMO_PAUSED
REQUEST = ModelRequest((), (), ({"role": "user", "content": "hola"},))
DEMO = demo_settings.parse(REQUIRED, turn_seconds=90.0, press_wait=PRESS_WAIT)


class Switch:
    def __init__(self, paused: bool = False) -> None:
        self.is_paused, self.reads, self.log = paused, 0, list[str]()

    def paused(self) -> bool:
        self.reads += 1
        self.log.append("control")
        return self.is_paused


class Ledger:
    """Room or not; with `hold` set, `has_room` waits for `release` so threads pile up."""

    def __init__(self, room: bool = True) -> None:
        self.room, self.reads, self.log = room, 0, list[str]()
        self.raises: Exception | None = None
        self.hold, self.release = False, threading.Event()
        self.on_read: Callable[[], None] = lambda: None

    def has_room(self, settings: ModelSettings, request: ModelRequest) -> bool:
        self.reads += 1
        self.log.append("room")
        if self.hold:
            assert self.release.wait(5)
        self.on_read()
        if self.raises is not None:
            raise self.raises
        return self.room

    def admit(self, settings: ModelSettings, request: ModelRequest) -> AttemptTicket | None:
        self.log.append("admit")
        return AttemptTicket("ticket")

    def settle(self, ticket: AttemptTicket, usage: Usage | None) -> None:
        self.log.append(f"settle {ticket.reference} {usage}")


class Store:
    """The daily counters: `room` answers, `raises` fails, and every call is kept."""

    def __init__(self, room: bool = True) -> None:
        self.room, self.calls = room, list[tuple[object, ...]]()
        self.raises: Exception | None = None

    def _answer(self, *args: object) -> bool:
        self.calls.append(args)
        if self.raises is not None:
            raise self.raises
        return self.room

    def count_create(self, session_hash: bytes, ip: str) -> bool:
        return self._answer("create", session_hash, ip)

    def count_turn(self, ip: str) -> bool:
        return self._answer("turn", ip)


COUNTERS = Store()


def running() -> bool:  # the scheduler thread is alive
    return True


def policy(switch: Switch, ledger: Ledger) -> tuple[web_demo.Policy, Clock]:
    clock = Clock()
    return web_demo.Policy(switch, ledger, REQUEST, COUNTERS, alive=running, monotonic=clock), clock


def test_the_gate_reads_the_switch_before_the_ledger_on_every_attempt() -> None:  # O5, S5.3
    switch, ledger = Switch(), Ledger()
    switch.log = ledger.log
    gate = web_demo.Gate(switch, ledger)
    ticket = gate.admit(MODEL_SETTINGS, REQUEST)
    assert ticket is not None
    gate.settle(ticket, Usage(1, 2))
    assert gate.admit(MODEL_SETTINGS, REQUEST) is not None
    assert ledger.log == ["control", "admit", f"settle ticket {Usage(1, 2)}", "control", "admit"]
    switch.is_paused = True
    assert gate.admit(MODEL_SETTINGS, REQUEST) is None  # refused: nothing sent, nothing reserved
    assert ledger.log[4:] == ["admit", "control"] and switch.reads == 3  # no ledger admit


@pytest.mark.parametrize(
    ("paused", "room", "raises"),
    [(True, True, None), (False, False, None), (False, True, RuntimeError("boom"))],
    ids=["paused", "no room for the reference request", "the ledger raises"],
)
def test_the_policy_answers_demo_paused(paused: bool, room: bool, raises: Exception | None) -> None:
    ledger = Ledger(room)
    ledger.raises = raises
    found, _ = policy(Switch(paused), ledger)
    assert found.admit() is PAUSED


def test_a_paused_demo_reads_no_ledger() -> None:  # control first, then the ledger
    ledger = Ledger()
    found, _ = policy(Switch(True), ledger)
    assert found.admit() is PAUSED and ledger.reads == 0


def test_the_policy_answer_is_kept_for_about_a_second() -> None:  # log D93: running, room
    switch, ledger = Switch(), Ledger()
    found, clock = policy(switch, ledger)
    assert [found.admit() for _ in range(50)] == [None] * 50
    switch.is_paused = True
    clock.now += web_demo.ADMIT_SECONDS - 0.01
    assert found.admit() is None and (switch.reads, ledger.reads) == (1, 1)  # still cached
    clock.now += 0.01
    assert found.admit() is PAUSED and switch.reads == 2  # read again: the pause is seen
    switch.is_paused = False
    assert found.admit() is PAUSED and switch.reads == 2  # a refusal is kept as long
    clock.now += web_demo.ADMIT_SECONDS
    assert found.admit() is None and switch.reads == 3


def test_concurrent_requests_cost_one_read() -> None:  # log D93: thread-safe
    ledger = Ledger()
    ledger.hold = True
    found, _ = policy(Switch(), ledger)
    answers: list[WebErrorCode | None] = []
    threads = [threading.Thread(target=lambda: answers.append(found.admit())) for _ in range(8)]
    for thread in threads:
        thread.start()
    ledger.release.set()
    for thread in threads:
        thread.join(5)
    assert answers == [None] * 8 and ledger.reads == 1


def test_a_slow_read_still_serves_the_waiters() -> None:  # log D96: the clock is read after it
    clock, ledger = Clock(), Ledger()
    ledger.hold = True
    ledger.on_read = lambda: setattr(clock, "now", clock.now + 3 * web_demo.ADMIT_SECONDS)
    found = web_demo.Policy(Switch(), ledger, REQUEST, COUNTERS, alive=running, monotonic=clock)
    answers: list[WebErrorCode | None] = []
    threads = [threading.Thread(target=lambda: answers.append(found.admit())) for _ in range(8)]
    for thread in threads:
        thread.start()
    ledger.release.set()
    for thread in threads:
        thread.join(5)
    assert answers == [None] * 8 and ledger.reads == 1


def test_a_refusal_of_the_daily_counters_is_rate_limited() -> None:  # O3, log D94, D100
    store, who = Store(), Visitor(b"s" * 32, "203.0.113.7")
    found = web_demo.Policy(Switch(), Ledger(), REQUEST, store, alive=running)
    assert (found.count_create(who), found.count_turn(who)) == (None, None)
    store.room = False
    limited = WebErrorCode.RATE_LIMITED
    assert (found.count_create(who), found.count_turn(who)) == (limited, limited)
    assert store.calls == [("create", b"s" * 32, "203.0.113.7"), ("turn", "203.0.113.7")] * 2
    store.raises = RuntimeError("the store is down")  # the registry's `_ask`: `demo_paused`
    with pytest.raises(RuntimeError):
        found.count_create(who)
    with pytest.raises(RuntimeError):
        found.count_turn(who)


def test_the_startup_checks_pass_for_el_hornero() -> None:
    assert web_demo.settings_error("el-hornero", DEMO) is None


@pytest.mark.parametrize(
    ("company", "demo", "settings", "error"),
    [
        ("otra", DEMO, MODEL_SETTINGS, "DALE_WEB_COMPANY must be el-hornero in demo mode"),
        (
            "el-hornero",
            replace(DEMO, retention_days=NOTICE.retention_days + 1),
            MODEL_SETTINGS,
            f"DALE_DEMO_RETENTION_DAYS must be {NOTICE.retention_days}, the notice's retention",
        ),
        (
            "el-hornero",
            DEMO,
            replace(MODEL_SETTINGS, model="claude-unpriced"),
            "the configured model has no runtime price entry",
        ),
    ],
    ids=["company", "retention", "price"],
)
def test_the_startup_checks_name_what_is_wrong(
    company: str, demo: demo_settings.DemoSettings, settings: ModelSettings, error: str
) -> None:  # S4.8, review of slice 3
    assert web_demo.settings_error(company, demo, settings) == error


@pytest.mark.parametrize(
    "base_url",
    [None, "", "http://127.0.0.1:9099", "http://localhost:9099/", "http://[::1]:9099"],
    ids=["unset", "empty", "ipv4", "localhost", "ipv6"],
)
def test_the_model_url_may_be_unset_or_loopback(base_url: str | None) -> None:  # log D134
    env = {} if base_url is None else {"ANTHROPIC_BASE_URL": base_url}
    assert web_demo.model_url_error(env) is None


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.example.com",
        "http://10.0.0.5:9099",
        "http://127.0.0.1.example.com",
        "http://localhost.example.com",
        "http://user@127.0.0.1@example.com",
        "http://0.0.0.0:9099",
        "http://127.1",  # loopback to a resolver, but not a spelling we parse
        "ftp://127.0.0.1",
        "127.0.0.1:9099",
        "not a url",
        "http://[::1",
    ],
)
def test_a_model_url_that_leaves_this_machine_is_refused(base_url: str) -> None:  # log D134
    error = web_demo.model_url_error({"ANTHROPIC_BASE_URL": base_url})
    assert error == "ANTHROPIC_BASE_URL must point at this machine in demo mode"
    assert base_url not in error


@pytest.mark.parametrize(
    "proxy",
    [form(f"{name}_proxy") for name in ("http", "https", "all") for form in (str.lower, str.upper)],
)
def test_a_proxy_with_a_model_url_is_refused(proxy: str) -> None:  # log D134 (the SDK follows it)
    env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9099", proxy: "http://proxy.example.com:3128"}
    error = web_demo.model_url_error(env)
    assert error == "ANTHROPIC_BASE_URL must not be set together with a proxy variable in demo mode"
    assert "proxy.example.com" not in error


def test_an_empty_proxy_variable_is_no_proxy() -> None:  # log D134 (the SDK ignores it too)
    env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9099", "http_proxy": ""}
    assert web_demo.model_url_error(env) is None


def test_a_proxy_without_a_model_url_is_not_this_checks_business() -> None:  # log D134
    assert web_demo.model_url_error({"HTTPS_PROXY": "http://proxy.example.com:3128"}) is None


def test_a_userinfo_that_looks_like_a_host_does_not_change_the_host() -> None:  # log D134
    assert (
        web_demo.model_url_error({"ANTHROPIC_BASE_URL": "http://evil.com@127.0.0.1:9099"}) is None
    )


class Visitors:
    def __init__(self, made: Result[SessionCustomer]) -> None:
        self.made, self.asked = made, list[tuple[str, str]]()

    def create_visitor(self, company_slug: str, template_code: str) -> Result[SessionCustomer]:
        self.asked.append((company_slug, template_code))
        return self.made


def test_a_visitor_that_cannot_be_created_builds_nothing() -> None:  # S14.5
    visitors = Visitors(Failure(ErrorCode.RULES_UNAVAILABLE))

    def never(*_: object, **__: object) -> object:
        raise AssertionError("composed without a visitor")

    build = web_demo.visitor_backends(
        visitors,
        "el-hornero",
        "C-001",
        never,  # type: ignore[arg-type]
    )
    with pytest.raises(BackendUnavailableError) as raised:
        build()
    assert raised.value.code is ErrorCode.RULES_UNAVAILABLE
    assert visitors.asked == [("el-hornero", "C-001")]


def test_a_requests_cost_is_its_calls_at_the_runtime_price() -> None:  # design §12, log D105
    calls = [Usage(100, 20, 3, 400), Usage(10, 2, 0, 50)]
    each = [cost_micros(u, PRICES[MODEL_SETTINGS.model]) for u in calls]
    assert web_demo.cost_of(calls) == sum(each) and min(each) > 0 and web_demo.cost_of([]) == 0


def test_a_reply_saves_the_text_then_its_events_usage_and_error_in_one_write() -> None:  # D102
    store, ref, used = Mock(), UUID(int=5), (Usage(1, 1, 0, 0),)
    backend = FakeBackend([TurnResult((HELLO,), ErrorCode.MODEL_UNAVAILABLE, used)])
    reply = WebConversation(ref, backend).turn(CustomerText("hola"))
    saved = web_demo.Transcripts(store, events=500)
    saved.opened(ref, UUID(int=6), b"h" * 32, NOTICE.version)
    saved.replied(ref, "hola", reply.envelope, used)
    saved.replied(ref, None, reply.envelope, ())  # a press has no text
    kinds = [[kind for kind, _ in call.args[1]] for call in store.add.call_args_list]
    assert kinds == [["customer_text", "event", "usage", "error"], ["event", "error"]]


def test_writes_stop_at_the_event_cap(caplog: pytest.LogCaptureFixture) -> None:
    """O9 S9.7 (log D111, D121): a write past the cap is refused, and so is every later one; the
    counts are kept for the newest `kept` conversations opened, so memory stays bounded, and a
    conversation whose count was dropped is refused rather than counted again from zero."""
    store = Mock()
    reply = WebConversation(UUID(int=5), FakeBackend([TurnResult((HELLO,), None, ())])).turn(
        CustomerText("hola")
    )
    saved = web_demo.Transcripts(store, events=5, kept=2)
    oldest, full, newest = UUID(int=1), UUID(int=2), UUID(int=3)
    for ref in (oldest, full):
        saved.opened(ref, UUID(int=9), b"h" * 32, NOTICE.version)
    saved.replied(full, "hola", reply.envelope, ())  # 2 rows: the text and the event
    saved.replied(full, "hola", reply.envelope, ())  # 4
    for text in ("hola", None):  # 6 and then 5 would pass the cap: refused, and stays so
        saved.replied(full, text, reply.envelope, ())
    saved.replied(oldest, "hola", reply.envelope, ())  # another conversation still writes
    saved.opened(newest, UUID(int=9), b"h" * 32, NOTICE.version)  # drops the oldest count
    saved.replied(oldest, None, reply.envelope, ())  # 3 rows would fit: dropped, refused
    saved.replied(UUID(int=4), None, reply.envelope, ())  # never opened here
    saved.replied(newest, "hola", reply.envelope, ())
    assert [call.args[0] for call in store.add.call_args_list] == [full, full, oldest, newest]
    assert (saved.full, saved.failures) == (4, 0)  # a refusal is no failed write (log D123)
    assert {(r.levelname, r.msg) for r in caplog.records} == {("WARNING", "transcript full: %s")}
