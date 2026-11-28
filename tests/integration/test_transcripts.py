"""Demo transcripts on real Postgres (O9 S9.1, S9.2; O7; O3 S3.6; DD40; log D102, D103): what a
turn and a press save, that no row holds the client's address, user agent, token, cookie or a
header, and that a sink that cannot write changes no reply, is counted and logs no text."""

import base64
import json
import logging
import re
from typing import Any

import httpx2 as httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from starlette.testclient import TestClient

from dale.apps import web_demo
from dale.apps.demo.control import SqlControl
from dale.apps.demo.ledger import cost_micros
from dale.apps.demo.prices import PRICES
from dale.apps.demo.tables import TOKENS, transcript, transcript_event
from dale.apps.demo.transcripts import SqlTranscripts
from dale.brain.application.model_port import MODEL_SETTINGS, Usage
from dale.brain.infrastructure import tables as brain
from dale.channels.web.demo import NOTICE
from dale.channels.web.session import COOKIE, session_hash
from dale.shared.clock import FrozenClock
from tests.integration.test_proposals import NOW
from tests.integration.test_web_confirm import SHOP
from tests.integration.test_web_demo import (
    HELLO,
    SECRET,
    SESSIONS,
    SITE,
    Client,
    Host,
    demo_db,
    host,
    post,
)

pytestmark = pytest.mark.integration
MARK = "zorzal-7c1e"  # first, so a truncated quote of the text still holds it
TEXT = f"{MARK} quiero 20 colas de dos y cuarto"
IP, AGENT, PROBE = "203.0.113.7", "Mozilla/5.0 (Sonda 7c1e)", "sonda-cabecera-91f4"
UUIDS = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ = demo_db  # the fixture, imported for pytest


def sink(db: Engine) -> web_demo.Transcripts:
    return web_demo.Transcripts(SqlTranscripts(db, FrozenClock(NOW)))


def call(h: Host, path: str, body: Any) -> httpx.Response:
    headers = {"origin": SITE, "content-type": "application/json", "user-agent": AGENT}
    headers |= {"x-probe": PROBE, "cookie": f"{COOKIE}={SESSIONS[0]}"}
    return h.http.post(path, headers=headers, json=body)


def flow(h: Host) -> list[tuple[int, Any]]:
    h.http = TestClient(h.http.app, SITE, client=(IP, 1))
    made = call(h, "/v1/conversations", {"notice_version": NOTICE.version})
    talk = f"/v1/conversations/{made.json()['conversation_id']}"
    turned = call(h, f"{talk}/messages", {"text": TEXT})
    pid = turned.json()["pending_proposal_id"]
    pressed = call(h, f"{talk}/confirm", {"proposal_id": pid})
    return [(r.status_code, r.json()) for r in (made, turned, pressed)]


def saved(db: Engine, ref: str) -> tuple[tuple[Any, ...], list[tuple[str, Any]]]:
    t, e = transcript.c, transcript_event.c
    with db.connect() as conn:
        query = sa.select(t.session_hash, t.notice_version, t.brain_conversation_id)
        head = conn.execute(query.where(t.conversation_ref == ref)).one()
        events = sa.select(e.kind, e.body).where(e.conversation_ref == ref)
        rows = conn.execute(events.order_by(e.seq))
        return tuple(head), [tuple(row) for row in rows]


def test_a_turn_and_a_press_are_saved_with_usage_and_cost(demo_db: Engine) -> None:  # S9.1, O7
    h = host(demo_db, Client(*SHOP, HELLO), transcripts=sink(demo_db))
    (_, made), (_, turned), (_, pressed) = flow(h)
    (hashed, version, brain_id), rows = saved(demo_db, made["conversation_id"])
    assert (hashed, version) == (session_hash(SECRET.encode(), SESSIONS[0]), NOTICE.version)
    with demo_db.connect() as conn:  # the brain conversation the turn opened
        assert list(conn.execute(sa.select(brain.conversation.c.id)).scalars()) == [brain_id]
    shown = [*turned["events"], *pressed["events"]]
    kinds = ["customer_text", *["event"] * len(turned["events"]), *["usage"] * len(SHOP)]
    assert [kind for kind, _ in rows] == kinds + ["event"] * len(pressed["events"])
    assert rows[0][1] == {"text": TEXT}
    assert [body for kind, body in rows if kind == "event"] == shown  # as sent, in order
    assert {"ToolCalled", "ProposalSummary", "OrderConfirmed"} <= {e["type"] for e in shown}
    assert shown[-1]["type"] == "VerdictIssued" and shown[-1]["data"]["verdict"] == "verified"
    tokens = Usage(120, 30, 0, 900)  # what each scripted call reports
    cost = cost_micros(tokens, PRICES[MODEL_SETTINGS.model])
    row = {"model": MODEL_SETTINGS.model, **{k: getattr(tokens, k) for k in TOKENS}}
    assert cost > 0 and [b for k, b in rows if k == "usage"] == [row | {"cost_micros": cost}] * 3
    SqlControl(demo_db, FrozenClock(NOW)).pause()  # the gate refuses the next call
    talk = f"/v1/conversations/{made['conversation_id']}"
    assert call(h, f"{talk}/messages", {"text": "hola"}).status_code == 503
    assert post(h, f"{talk}/messages", {"text": "ajeno"}, 1).status_code == 404  # writes nothing
    _, rows = saved(demo_db, made["conversation_id"])
    assert rows[-3] == ("customer_text", {"text": "hola"}) and rows[-2][1]["type"] == "SystemNotice"
    assert rows[-1] == ("error", {"code": "model_unavailable"})  # a failure code (O9)


def test_no_row_holds_an_address_agent_token_cookie_or_header(demo_db: Engine) -> None:  # S9.2
    flow(host(demo_db, Client(*SHOP, HELLO), transcripts=sink(demo_db)))
    token = SESSIONS[0]
    clear = [IP, AGENT, PROBE, token, COOKIE, "x-probe", "user-agent", "203.0.113"]
    raw = base64.urlsafe_b64decode(token + "=")
    with demo_db.connect() as conn:
        lines = list(conn.exec_driver_sql("SELECT t::text FROM demo.transcript t").scalars())
        lines += conn.exec_driver_sql("SELECT e::text FROM demo.transcript_event e").scalars()
        hashes = list(conn.execute(sa.select(transcript.c.session_hash)).scalars())
    assert len(lines) > 10 and TEXT in "".join(lines)  # every column of every row, as text
    for line in lines:
        assert not [p for p in clear if p.lower() in line.lower()] and raw.hex() not in line, line
    for hashed in hashes:  # bytea: neither the token nor its bytes nor the address
        assert not [part for part in (token.encode(), raw, IP.encode()) if part in hashed]


def test_a_failing_sink_leaves_every_reply_unchanged_and_is_counted(
    demo_db: Engine, engines: dict[str, Engine], caplog: pytest.LogCaptureFixture
) -> None:  # O9: logged and counted, never a changed reply
    written = flow(host(demo_db, Client(*SHOP, HELLO), transcripts=sink(demo_db)))
    failing = sink(engines["dale_verifier"])  # no USAGE on `demo`: every write raises
    with caplog.at_level(logging.DEBUG):
        failed = flow(host(demo_db, Client(*SHOP, HELLO), transcripts=failing))
    assert [code for code, _ in failed] == [201, 200, 200]
    masked = [UUIDS.sub("<id>", json.dumps(replies)) for replies in (written, failed)]
    assert masked[0] == masked[1]  # status and body, ids aside
    assert failing.failures == 3  # the head, the turn (text and reply) and the press
    assert "transcript write failed: ProgrammingError" in caplog.text
    assert MARK not in caplog.text and IP not in caplog.text
    with demo_db.connect() as conn:  # only the first host's conversation was saved
        assert conn.execute(sa.select(sa.func.count()).select_from(transcript)).scalar_one() == 1
