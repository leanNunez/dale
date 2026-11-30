"""The nightly reset on real Postgres (O11 S11.1-S11.9, O6 S6.1; design §6; DD32, DD33): the
scheduler's tick over `web_demo.registry`, scripted turns held in flight on threads, and the
reseed of El Hornero with the brain's reset. The reseed runs only once nothing is in flight and
every conversation has ended; the reset resumes only a pause it owns; a deploy pause defers it."""

import dataclasses
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from typing import cast
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from dale.apps import web_demo
from dale.apps.demo import reset
from dale.apps.demo import tables as t
from dale.apps.demo.cli import ALERT, URL_VARIABLE, main
from dale.apps.demo.control import SqlControl
from dale.apps.demo.reset import Drain, Scheduler
from dale.brain.infrastructure import tables as brain
from dale.brain.infrastructure.reset import reset_brain
from dale.channels.web.demo import NOTICE
from dale.channels.web.registry import DemoRegistry
from dale.erp_sim.infrastructure import tables as erp
from dale.erp_sim.infrastructure.facade import SqlVisitorCustomers
from dale.erp_sim.infrastructure.seed import el_hornero, reseed
from dale.shared.clock import FrozenClock
from tests.conftest import role_url
from tests.integration.conftest import clear_conversations, seed
from tests.integration.test_proposals import NOW  # 09:00 in Buenos Aires: today's 04:00 passed
from tests.integration.test_web_demo import (
    DEMO,
    HELLO,
    Client,
    Host,
    answer,
    host,
    opened,
    post,
    say,
    visitors,
)

pytestmark = pytest.mark.integration
WAIT = 5.0
TEXT = "Quiero 40 cajas, mi DNI es 30111222"
KEPT = (t.spend_day, t.spend_request, t.transcript, t.transcript_event)  # S11.6, design §5


class Sink:
    failures = full = 0


class Watched:
    """The registry as the reset sees it, telling the test once the reset waits on the drain."""

    def __init__(self, registry: DemoRegistry) -> None:
        self.registry, self.waiting = registry, threading.Event()

    def __getattr__(self, name: str) -> object:
        return getattr(self.registry, name)

    def wait_idle(self, timeout: float) -> bool:
        self.waiting.set()
        return self.registry.wait_idle(timeout)


@pytest.fixture
def world(app: Engine, engines: dict[str, Engine]) -> Iterator[Engine]:
    """El Hornero with no visitor, a running demo and no demo rows; all of it put back after."""

    def clear() -> None:
        clear_conversations(app)
        reseed(app)
        seed(engines)
        with engines["dale_owner"].begin() as conn:
            for table in (t.spend_request, t.spend_day, t.counter, t.transcript, t.host_status):
                conn.execute(sa.delete(table))

    clear()
    SqlControl(app, FrozenClock(NOW)).resume()
    yield app
    clear()


def ticks(db: Engine, registry: DemoRegistry, drain: float = 240.0) -> tuple[Scheduler, Watched]:
    demo = dataclasses.replace(DEMO, drain_seconds=drain)
    found, watched = reset.nightly(db, FrozenClock(NOW), demo, Sink()), Watched(registry)
    found.drain = cast(Drain, watched)
    return found, watched


def reseeds(monkeypatch: pytest.MonkeyPatch, h: Host, fail: bool = False) -> list[tuple[int, int]]:
    """Records the registry's in-flight and live counts each time the reseed starts."""
    seen, real = list[tuple[int, int]](), reset.reseed_demo

    def watched(engine: Engine) -> None:
        seen.append((h.registry.in_flight(), h.registry.live()))
        if fail:
            raise RuntimeError(TEXT)
        real(engine)

    monkeypatch.setattr(reset, "reseed_demo", watched)
    return seen


def held() -> tuple[Callable[[], None], threading.Event, threading.Event]:
    inside, go = threading.Event(), threading.Event()

    def hold() -> None:
        inside.set()
        assert go.wait(WAIT)

    return hold, inside, go


def control(db: Engine) -> tuple[object, ...]:
    with db.connect() as conn:
        c = t.control.c
        return tuple(conn.execute(sa.select(c.paused, c.reason, c.last_reset_result)).one())


def count(db: Engine, table: sa.Table, *where: sa.ColumnElement[bool]) -> int:
    with db.connect() as conn:
        return conn.scalar(sa.select(sa.func.count()).select_from(table).where(*where)) or 0


def brain_rows(db: Engine) -> int:
    return sum(count(db, table) for table in brain.METADATA.sorted_tables)


def rows(db: Engine) -> list[list[tuple[object, ...]]]:
    with db.connect() as conn:
        return [[tuple(r) for r in conn.execute(sa.select(table))] for table in KEPT]


def handoff_note(db: Engine) -> None:
    """A handoff note on the visitor's brain conversation (design §6 step 4)."""
    c, note = (
        brain.conversation.c,
        {"reason": "other", "note": TEXT, "created_at": NOW, "id": uuid4()},
    )
    with db.begin() as conn:
        found = conn.execute(sa.select(c.company_id, c.id.label("conversation_id"), c.customer_id))
        conn.execute(sa.insert(brain.handoff_request).values(**found.one()._asdict(), **note))


def test_a_reset_with_none_in_flight_ends_reseeds_and_resumes(
    world: Engine, engines: dict[str, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:  # S11.1, S11.6, design §6 step 4
    sink = web_demo.transcripts(world, DEMO, FrozenClock(NOW))
    h = host(world, Client(HELLO), Client(HELLO), transcripts=sink)
    talk = opened(h)
    assert answer(say(h, talk, "Hola"))[1] is None
    handoff_note(world)
    kept, seen = rows(engines["dale_owner"]), reseeds(monkeypatch, h)
    assert all(kept) and visitors(world) and brain_rows(world) == 2  # conversation, handoff
    ticks(world, h.registry)[0].tick()
    assert seen == [(0, 0)]  # nothing in flight and every conversation ended
    assert answer(say(h, talk, "Hola")) == (410, "demo_reset")
    assert (visitors(world), brain_rows(world), rows(engines["dale_owner"])) == ([], 0, kept)
    assert count(world, erp.customer, erp.customer.c.code == "C-001") == 1  # the template
    assert control(world) == (False, "reset", "ok")
    h.tick.now += web_demo.ADMIT_SECONDS
    assert opened(h)  # resumed


def test_a_turn_in_flight_delays_the_reseed_and_a_request_meanwhile_is_paused(
    world: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:  # S11.2
    hold, inside, go = held()
    h = host(world, Client(HELLO, after={1: hold}))
    talk, seen = opened(h), reseeds(monkeypatch, h)
    found, watched = ticks(world, h.registry)
    with ThreadPoolExecutor(2) as pool:
        turn = pool.submit(say, h, talk, "Hola")
        assert inside.wait(WAIT)
        ticking = pool.submit(found.tick)
        assert watched.waiting.wait(WAIT)
        h.tick.now += web_demo.ADMIT_SECONDS
        refused = post(h, "/v1/conversations", {"notice_version": NOTICE.version}, session=1)
        assert answer(refused)[1] == answer(say(h, talk, "Otra"))[1] == "demo_paused"
        assert seen == [] and visitors(world) and control(world)[:2] == (True, "reset")
        go.set()
        assert answer(turn.result(WAIT))[1] is None
        ticking.result(WAIT)
    assert seen == [(0, 0)] and visitors(world) == [] and control(world) == (False, "reset", "ok")


def test_a_drain_timeout_runs_no_reseed_stays_paused_and_keeps_the_ids(
    world: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:  # S11.3, design §6 step 2
    hold, inside, go = held()
    h = host(world, Client(HELLO, after={1: hold}))
    talk, seen = opened(h), reseeds(monkeypatch, h)
    found = ticks(world, h.registry, drain=0.2)[0]
    with ThreadPoolExecutor(1) as pool:
        turn = pool.submit(say, h, talk, "Hola")
        assert inside.wait(WAIT)
        found.tick()  # the bound elapses with the turn in flight
        go.set()
        assert answer(turn.result(WAIT))[1] is None
    assert (seen, found.reset_failures) == ([], 1) and visitors(world)
    assert control(world) == (True, "reset", "drain_timeout")
    SqlControl(world, FrozenClock(NOW)).resume()  # the operator's
    h.tick.now += web_demo.ADMIT_SECONDS
    assert answer(say(h, talk, "Hola"))[1] is None  # reopened: the id is still live


def test_a_failed_reseed_stays_paused_status_reports_it_and_a_resume_reopens(
    world: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:  # S11.4, the reopen choice (log D152)
    h = host(world, Client(HELLO), Client(HELLO))
    talk, seen = opened(h), reseeds(monkeypatch, h, fail=True)
    found = ticks(world, h.registry)[0]
    found.tick()
    assert (seen, found.reset_failures) == ([(0, 0)], 1)
    assert control(world) == (True, "reset", "reseed_failed")
    code = main(["status"], {URL_VARIABLE: role_url("dale_app")}, clock=FrozenClock(NOW))
    said = capsys.readouterr().out
    assert code == ALERT and said.startswith("control: paused (reset) since ")
    assert f"last reset: reseed_failed at {NOW.astimezone(UTC).isoformat()}\n" in said
    assert answer(say(h, talk, "Hola"))[1] == "demo_reset"
    SqlControl(world, FrozenClock(NOW)).resume()
    h.tick.now += web_demo.ADMIT_SECONDS
    assert opened(h)  # the registry reopened: the operator's resume serves again


@pytest.mark.parametrize("reason", ["operator", "initial"])
def test_under_a_pause_it_did_not_take_the_reset_runs_and_keeps_the_pause(
    world: Engine, engines: dict[str, Engine], reason: str
) -> None:  # S11.5, log D109
    h = host(world, Client(HELLO))
    talk = opened(h)
    with engines["dale_owner"].begin() as conn:
        conn.execute(sa.update(t.control).values(paused=True, reason=reason))
    ticks(world, h.registry)[0].tick()
    assert answer(say(h, talk, "Hola"))[1] == "demo_reset" and visitors(world) == []
    assert control(world) == (True, reason, "ok")


def test_under_a_deploy_pause_the_reset_waits_for_the_resume(
    world: Engine, caplog: pytest.LogCaptureFixture
) -> None:  # S11.8; log D177: the deferral asks for the reset, so the resume hands it the pause
    h = host(world, Client(HELLO))
    talk, switch = opened(h), SqlControl(world, FrozenClock(NOW))
    switch.pause("deploy")
    found = ticks(world, h.registry)[0]
    found.tick()
    found.tick()
    assert (h.registry.live(), len(visitors(world)), found.reset_failures) == (1, 1, 1)
    assert control(world) == (True, "deploy", None)
    assert "demo reset deferred: the demo is paused for a deploy" in caplog.messages
    assert switch.resume("deploy").state.reason == "reset"  # never open on the old data (D172)
    assert visitors(world) and control(world) == (True, "reset", None)
    found.tick()
    assert answer(say(h, talk, "Hola"))[1] == "demo_reset" and visitors(world) == []
    assert control(world) == (False, "reset", "ok")


def test_a_deploy_over_a_failed_reset_keeps_the_new_host_paused_until_its_resume(
    world: Engine, engines: dict[str, Engine]
) -> None:  # log D158: the deploy takes the reset's pause over and asks for the reset again
    SqlVisitorCustomers(world).create_visitor(el_hornero.SLUG, "C-001")
    with engines["dale_owner"].begin() as conn:
        failed = {"last_reset_at": NOW - timedelta(hours=1), "last_reset_result": "reseed_failed"}
        conn.execute(sa.update(t.control).values(paused=True, reason="reset", **failed))
    switch = SqlControl(world, FrozenClock(NOW))
    switch.pause("deploy")
    found = ticks(world, host(world, Client(HELLO)).registry)[0]
    found.tick()  # the new host's first tick: no reseed, and the smoke check sees it paused
    assert visitors(world) and control(world) == (True, "deploy", "reseed_failed")
    switch.resume("deploy")
    assert control(world) == (True, "reset", "reseed_failed")  # handed back, never open (D172)
    found.tick()
    assert visitors(world) == [] and control(world) == (False, "reset", "ok")


def test_a_deploy_during_the_drain_keeps_its_pause_after_the_reset(
    world: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:  # log D158: the reset's `ok` lifts only its own pause
    hold, inside, go = held()
    h = host(world, Client(HELLO, after={1: hold}))
    talk, seen = opened(h), reseeds(monkeypatch, h)
    found, watched = ticks(world, h.registry)
    with ThreadPoolExecutor(2) as pool:
        turn = pool.submit(say, h, talk, "Hola")
        assert inside.wait(WAIT)
        ticking = pool.submit(found.tick)
        assert watched.waiting.wait(WAIT)
        SqlControl(world, FrozenClock(NOW)).pause("deploy")
        go.set()
        assert answer(turn.result(WAIT))[1] is None
        ticking.result(WAIT)
    assert seen == [(0, 0)] and control(world) == (True, "deploy", "ok")


def test_a_brain_reset_that_fails_rolls_the_reseed_back(
    world: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:  # log D152, D158: one transaction, so the old set stays whole
    h = host(world, Client(HELLO))
    assert answer(say(h, opened(h), "Hola"))[1] is None
    handoff_note(world)

    def failing(bind: Engine | sa.Connection, company: UUID) -> None:
        reset_brain(bind, company)
        raise RuntimeError(TEXT)

    monkeypatch.setattr(reset, "reset_brain", failing)
    ticks(world, h.registry)[0].tick()
    assert visitors(world) and brain_rows(world) == 2
    assert control(world) == (True, "reset", "reseed_failed")


@pytest.mark.parametrize("result", ["reseed_failed", "drain_timeout"])
def test_a_requested_reset_that_fails_clears_the_request_and_is_not_run_again(
    world: Engine, engines: dict[str, Engine], monkeypatch: pytest.MonkeyPatch, result: str
) -> None:  # log D150, D158: only a failure under a deploy keeps the request
    with engines["dale_owner"].begin() as conn:  # last reset today: due only by the request
        conn.execute(sa.update(t.control).values(last_reset_at=NOW - timedelta(hours=1)))
    hold, inside, go = held()
    h = host(world, Client(HELLO, after={1: hold}))
    talk, seen = opened(h), reseeds(monkeypatch, h, fail=True)
    SqlControl(world, FrozenClock(NOW)).request_reset()
    found = ticks(world, h.registry, drain=0.2)[0]
    with ThreadPoolExecutor(1) as pool:
        if result == "drain_timeout":
            pool.submit(say, h, talk, "Hola")
            assert inside.wait(WAIT)
        found.tick()
        go.set()
    found.tick()
    found.tick()
    with world.connect() as conn:
        assert conn.scalar(sa.select(t.control.c.reset_requested_at)) is None
    assert control(world) == (True, "reset", result) and len(seen) == (result == "reseed_failed")


def test_a_host_that_starts_paused_for_a_reset_finishes_it_and_resumes(
    world: Engine, engines: dict[str, Engine]
) -> None:  # S11.9
    SqlVisitorCustomers(world).create_visitor(el_hornero.SLUG, "C-001")  # left by the crash
    with engines["dale_owner"].begin() as conn:  # last reset today: due only because of the pause
        done = {"last_reset_at": NOW - timedelta(hours=1), "last_reset_result": "ok"}
        conn.execute(sa.update(t.control).values(paused=True, reason="reset", **done))
    h = host(world, Client(HELLO))
    found = ticks(world, h.registry)[0]
    found.tick()
    assert visitors(world) == [] and control(world) == (False, "reset", "ok")
    found.tick()  # not due again
    assert control(world) == (False, "reset", "ok")
