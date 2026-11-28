"""The demo host end to end on the seeded database (W14 S14.1, S14.3-S14.5; O4 S4.2; O5 S5.1-S5.3,
S5.5; O7 S7.2; R11; log D93, D94): `web_demo.registry` over real Postgres, the live adapter on a
scripted client (no network, no key), and the real verifier process as the read-only role. Each
conversation gets its own visitor customer, both of two simultaneous presses are verified, no
failure binds anyone, and the kill switch and the spend cap stop a turn between two calls."""

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2 as httpx
import pytest
import sqlalchemy as sa
from anthropic.types import Message
from sqlalchemy import Engine
from starlette.testclient import TestClient

from dale.apps import web, web_demo
from dale.apps.demo import settings as demo_settings
from dale.apps.demo.control import SqlControl
from dale.apps.demo.settings import DemoSettings
from dale.apps.demo.tables import counter, spend_day, spend_request, transcript
from dale.brain.application.model_port import AttemptGate, ModelPort, ModelResponse
from dale.brain.infrastructure import tables as brain
from dale.brain.infrastructure.anthropic_model import AnthropicModel
from dale.channels.web.app import create_app
from dale.channels.web.conversations import PRESS_WAIT
from dale.channels.web.demo import NOTICE, TranscriptSink, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.guard import AllowList
from dale.channels.web.registry import DemoRegistry
from dale.channels.web.session import COOKIE
from dale.erp_sim.infrastructure import tables as erp
from dale.erp_sim.infrastructure.facade import SqlErpFacade, SqlVisitorCustomers
from dale.erp_sim.infrastructure.seed import el_hornero, reseed
from dale.erp_sim.public import SessionCustomer, VisitorCustomers
from dale.shared.clock import FrozenClock
from tests.integration.conftest import clear_conversations
from tests.integration.test_demo_control import seed
from tests.integration.test_proposals import NOW
from tests.integration.test_web_confirm import SHOP, verifier
from tests.unit.brain.test_loop import says
from tests.unit.brain.test_model_port import message
from tests.unit.channels.web.test_demo_registry import Clock

pytestmark = pytest.mark.integration
SITE, PEER, SECRET = "http://127.0.0.1:8000", "192.0.2.10", "k" * 32
SESSIONS = ("A" * 43, "B" * 42 + "A")  # two canonical session tokens
REQUIRED = {demo_settings.SECRET: SECRET, demo_settings.TEMPLATE: "C-001"}
REQUIRED[demo_settings.CONTACT] = "privacidad@example.com"
DEMO = demo_settings.parse(REQUIRED, turn_seconds=90.0, press_wait=PRESS_WAIT)
HELLO = says("Hola, ¿qué necesitás?")
CENTRO = el_hornero.row_id("zone", "Centro")


class Client:
    """The SDK client the live adapter sends to: scripted replies (the last one repeats), no
    network. `sent` counts the requests that reached it; `after[n]` runs once the n-th has."""

    def __init__(
        self, *script: ModelResponse, after: dict[int, Callable[[], object]] | None = None
    ):
        self.replies = [
            Message.model_validate(message(*r.content, stop=r.stop_reason)) for r in script
        ]
        self.sent, self.after = 0, after or {}

    @property
    def messages(self) -> "Client":
        return self

    def with_options(self, **_: Any) -> "Client":
        return self

    def create(self, **_: Any) -> Message:
        self.sent += 1
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if hook := self.after.get(self.sent):
            hook()
        return reply


class Open:
    """Step 8 that lets everything on, so the other cases run past the daily limits (log D94)."""

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        return None

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        return None


OPEN = Open()


@dataclass
class Host:
    http: TestClient
    registry: DemoRegistry
    clients: list[Client]
    built: list[Client]  # the clients a model was built over, in order
    tick: Clock


def host(
    db: Engine,
    *clients: Client,
    counters: web_demo.Counters | None = OPEN,
    visitors: VisitorCustomers | None = None,
    demo: DemoSettings = DEMO,
    transcripts: TranscriptSink | None = None,
) -> Host:
    """One scripted client per conversation, in the order they are built; `counters=None` is
    the production default, the daily SQL counters. No transcript is written unless a sink is
    given."""
    queue, built, clock, tick = list(clients), list[Client](), FrozenClock(NOW), Clock()

    def model(gate: AttemptGate) -> ModelPort:
        built.append(queue.pop(0))
        return AnthropicModel(built[-1], gate=gate, sleep=lambda _: None)  # type: ignore[arg-type]

    who = web_demo.template(SqlErpFacade(db, clock), el_hornero.SLUG, "C-001")
    assert isinstance(who, SessionCustomer)
    found = web_demo.registry(
        db,
        demo,
        who,
        web.ComposedBackend,
        verifier(),
        90.0,
        clock,
        model=model,
        counters=counters,
        visitors=visitors,
        monotonic=tick,
    )
    allow, ready = AllowList.loopback(8000), web.database_ready(db)
    app = create_app(allow, ready, None, found, NOTICE, SECRET.encode(), transcripts)
    return Host(TestClient(app, SITE, client=(PEER, 1)), found, list(clients), built, tick)


@pytest.fixture
def demo_db(app: Engine, engines: dict[str, Engine]) -> Iterator[Engine]:
    """El Hornero with no visitor, no spend, no counts and a running demo; all of it put back
    afterwards."""

    def clear() -> None:
        clear_conversations(app)
        reseed(app)  # removes every visitor customer
        seed(engines)  # `paused, initial`
        with engines["dale_owner"].begin() as conn:  # dale_app may not delete spend rows
            conn.execute(sa.delete(spend_request))
            conn.execute(sa.delete(spend_day))
            conn.execute(sa.delete(counter))
            conn.execute(sa.delete(transcript))  # its events go with it

    clear()
    SqlControl(app, FrozenClock(NOW)).resume()
    yield app
    clear()


def post(h: Host, path: str, body: Any, session: int = 0) -> httpx.Response:
    cookie = f"{COOKIE}={SESSIONS[session]}"
    headers = {"origin": SITE, "content-type": "application/json", "cookie": cookie}
    return h.http.post(path, headers=headers, json=body)


def opened(h: Host, session: int = 0) -> str:
    response = post(h, "/v1/conversations", {"notice_version": NOTICE.version}, session)
    assert response.status_code == 201, response.text
    return str(response.json()["conversation_id"])


def say(h: Host, talk: str, text: str, session: int = 0) -> httpx.Response:
    return post(h, f"/v1/conversations/{talk}/messages", {"text": text}, session)


def press(h: Host, talk: str, pid: str, session: int = 0) -> httpx.Response:
    return post(h, f"/v1/conversations/{talk}/confirm", {"proposal_id": pid}, session)


def answer(response: httpx.Response) -> tuple[int, str | None]:
    error = response.json()["error"]
    return response.status_code, None if error is None else error["code"]


def visitors(db: Engine) -> list[tuple[UUID, str, str, UUID]]:
    c = erp.customer
    query = sa.select(c.c.id, c.c.code, c.c.name, c.c.zone_id).where(c.c.code.like("V-%"))
    with db.connect() as conn:
        return [tuple(row) for row in conn.execute(query)]


def owners(db: Engine) -> set[UUID]:
    with db.connect() as conn:
        found = conn.execute(sa.select(brain.order_proposal.c.customer_id)).scalars()
        return set(found) | set(conn.execute(sa.select(brain.conversation.c.customer_id)).scalars())


def orders(db: Engine) -> list[UUID]:
    with db.connect() as conn:
        return list(conn.execute(sa.select(erp.sales_order.c.customer_id)).scalars())


def test_two_conversations_get_two_visitor_customers(demo_db: Engine) -> None:  # S14.1, S14.3
    h = host(demo_db, Client(*SHOP), Client(*SHOP))
    talks = [opened(h, 0), opened(h, 1)]
    made = visitors(demo_db)
    assert len(made) == 2 and len({v[0] for v in made}) == 2  # one new customer each
    template = next(r for r in el_hornero.build({})["customers"] if r["code"] == "C-001")
    assert {(name, zone) for _, _, name, zone in made} == {(template["name"], CENTRO)}
    assert orders(demo_db) == [] and owners(demo_db) == set()  # no orders, nothing bound yet
    for session, talk in enumerate(talks):
        assert say(h, talk, "quiero 20 colas de dos y cuarto", session).json()[
            "pending_proposal_id"
        ]
    assert owners(demo_db) == {v[0] for v in made}  # each conversation's own visitor only


def test_two_presses_at_once_are_both_verified(demo_db: Engine) -> None:  # S14.4, R11
    h = host(demo_db, Client(*SHOP, HELLO), Client(*SHOP, HELLO))
    talks = [opened(h, 0), opened(h, 1)]
    pids = [
        say(h, t, "quiero 20 colas", s).json()["pending_proposal_id"] for s, t in enumerate(talks)
    ]
    start = threading.Barrier(2)

    def pressed(session: int) -> httpx.Response:
        start.wait(5)
        return press(h, talks[session], pids[session], session)

    with ThreadPoolExecutor(2) as pool:
        both = list(pool.map(pressed, (0, 1)))
    for session, response in enumerate(both):
        assert answer(response) == (200, None)
        verdict = response.json()["events"][-1]["data"]
        assert (verdict["verdict"], verdict["unexpected_writes"]) == ("verified", 0)
        assert [o["proposal_id"] for o in verdict["stored_orders"]] == [pids[session]]
    assert sorted(orders(demo_db)) == sorted(v[0] for v in visitors(demo_db))
    for session, talk in enumerate(talks):  # neither conversation was ended
        assert answer(say(h, talk, "gracias", session)) == (200, None)


def test_a_failed_visitor_insert_creates_no_conversation(
    demo_db: Engine, engines: dict[str, Engine]
) -> None:  # S14.5: the read-only role cannot insert, and no other customer is bound
    h = host(demo_db, Client(HELLO), visitors=SqlVisitorCustomers(engines["dale_verifier"]))
    response = post(h, "/v1/conversations", {"notice_version": NOTICE.version})
    assert answer(response) == (503, "rules_unavailable")
    assert response.json()["conversation_id"] is None
    assert (visitors(demo_db), owners(demo_db), h.registry.live()) == ([], set(), 0)
    assert h.built == []  # no model was even built
    assert h.registry.wait_idle(0)  # its slot was released


def test_a_create_without_the_notice_creates_no_visitor(demo_db: Engine) -> None:  # S7.2
    h = host(demo_db, Client(HELLO))
    assert answer(post(h, "/v1/conversations", {})) == (403, "notice_not_accepted")
    assert (visitors(demo_db), h.registry.live(), h.clients[0].sent) == ([], 0, 0)


def test_the_production_counters_are_the_daily_counters(demo_db: Engine) -> None:  # D94, D100
    h = host(demo_db, Client(HELLO), counters=None)
    talk = opened(h)
    assert answer(say(h, talk, "hola")) == (200, None)
    with demo_db.connect() as conn:
        counts = conn.execute(sa.select(counter.c.kind, counter.c.count).order_by(counter.c.kind))
        assert list(counts) == [
            ("ip_conversations", 1),
            ("ip_turns", 1),
            ("session_conversations", 1),
        ]


def spend(engines: dict[str, Engine], micros: int) -> None:
    with engines["dale_owner"].begin() as conn:
        conn.execute(sa.update(spend_day).values(committed_micros=micros))


def proposals(db: Engine) -> int:
    with db.connect() as conn:
        return conn.execute(
            sa.select(sa.func.count()).select_from(brain.order_proposal)
        ).scalar_one()


@pytest.mark.parametrize("stop", ["pause", "cap"])
def test_a_stop_between_two_calls_sends_no_second_one(
    demo_db: Engine, engines: dict[str, Engine], stop: str
) -> None:  # S5.3, S4.2, then S5.1: the gate reads the switch and the ledger on every attempt
    switch = SqlControl(demo_db, FrozenClock(NOW))
    hooks: dict[str, Callable[[], object]] = {
        "pause": switch.pause,
        "cap": lambda: spend(engines, DEMO.daily_cap_micros),
    }
    model = Client(*SHOP, after={1: hooks[stop]})
    h = host(demo_db, model, Client(HELLO))
    talk = opened(h)
    response = say(h, talk, "quiero 20 colas")
    assert answer(response) == (503, "model_unavailable") and model.sent == 1
    assert (orders(demo_db), proposals(demo_db)) == ([], 0)
    h.tick.now += web_demo.ADMIT_SECONDS  # past the kept answer of step 6
    assert answer(say(h, talk, "hola")) == (503, "demo_paused") and model.sent == 1
    assert answer(post(h, "/v1/conversations", {"notice_version": NOTICE.version}, 1)) == (
        503,
        "demo_paused",
    )
    assert len(visitors(demo_db)) == 1


def test_an_unreadable_control_row_pauses_a_turn_and_a_press(
    demo_db: Engine, engines: dict[str, Engine]
) -> None:  # S5.2
    model = Client(*SHOP, HELLO)
    h = host(demo_db, model)
    talk = opened(h)
    pid = say(h, talk, "quiero 20 colas").json()["pending_proposal_id"]
    with engines["dale_owner"].begin() as conn:
        conn.exec_driver_sql("DELETE FROM demo.control")
    h.tick.now += web_demo.ADMIT_SECONDS
    assert answer(press(h, talk, pid)) == (503, "demo_paused")
    assert answer(say(h, talk, "hola")) == (503, "demo_paused")
    assert (orders(demo_db), model.sent) == ([], 3)


def test_a_resume_lets_a_turn_run_after_a_second(demo_db: Engine) -> None:  # S5.5, D93, D98
    model, switch = Client(HELLO), SqlControl(demo_db, FrozenClock(NOW))
    h = host(demo_db, model)
    talk = opened(h)
    switch.pause()
    assert answer(say(h, talk, "hola")) == (503, "model_unavailable")  # admitted on the kept
    h.tick.now += web_demo.ADMIT_SECONDS  # answer (D98), stopped by the gate before any call
    assert answer(say(h, talk, "hola")) == (503, "demo_paused") and model.sent == 0
    switch.resume()
    assert answer(say(h, talk, "hola")) == (503, "demo_paused")  # still the kept answer
    h.tick.now += web_demo.ADMIT_SECONDS
    assert answer(say(h, talk, "hola")) == (200, None) and model.sent == 1
