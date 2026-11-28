"""The daily counters of demo mode on real Postgres (O3 S3.1, S3.3, S3.5-S3.7; DD37; log D17, D70,
D99): a create counts its session and its IP in one transaction and a refusal consumes neither,
a turn counts its IP, two creates at the limit never both pass, an IPv6 client counts by its /64,
the IP is stored only as a keyed hash that changes every Buenos Aires day, and a store that fails
refuses with `demo_paused` before any visitor or model call."""

import hashlib
import hmac
import ipaddress
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import httpx2 as httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import Engine
from starlette.testclient import TestClient

from dale.apps import web_demo
from dale.apps.demo.counters import (
    IP_CONVERSATIONS,
    IP_TURNS,
    SESSION_CONVERSATIONS,
    SqlCounters,
    ip_subject,
)
from dale.apps.demo.settings import DemoSettings
from dale.apps.demo.tables import counter
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.session import COOKIE
from dale.shared.clock import FrozenClock
from tests.integration.conftest import waiting_on_a_lock
from tests.integration.test_proposals import NOW
from tests.integration.test_web_demo import (
    DEMO,
    HELLO,
    SECRET,
    SITE,
    Client,
    Host,
    answer,
    demo_db,
    host,
    say,
    visitors,
)
from tests.support.clocks import MIDNIGHT, Frozen

pytestmark = pytest.mark.integration
IP, OTHER = "203.0.113.7", "203.0.113.8"
NET, NEIGHBOUR, FOREIGN = "2001:db8:1:2::5", "2001:db8:1:2:ffff::9", "2001:db8:1:3::5"
_ = demo_db  # the fixture, imported for pytest


def token(n: int) -> str:
    """A canonical session token per number (the last character carries no padding bits)."""
    return "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[n] * 42 + "A"


def session(n: int) -> bytes:
    return hashlib.sha256(b"session %d" % n).digest()


@pytest.fixture
def db(engines: dict[str, Engine]) -> Iterator[Engine]:
    def clear() -> None:
        with engines["dale_owner"].begin() as conn:
            conn.execute(sa.delete(counter))

    clear()
    yield engines["dale_app"]
    clear()


def counters(db: Engine, clock: Any = None, **limits: Any) -> SqlCounters:
    return SqlCounters(db, replace(DEMO, **limits), clock or Frozen())


def rows(db: Engine) -> dict[tuple[date, str, bytes], int]:
    with db.connect() as conn:
        found = conn.execute(
            sa.select(counter.c.day, counter.c.kind, counter.c.subject, counter.c.count)
        )
        return {(day, kind, bytes(subject)): count for day, kind, subject, count in found}


def test_a_session_gets_three_conversations_a_day(db: Engine) -> None:  # S3.1
    found = counters(db)
    assert [found.count_create(session(0), IP) for _ in range(4)] == [True] * 3 + [False]
    assert found.count_create(session(1), IP)  # another session from the same address


def test_an_ip_gets_sixty_turns_a_day_across_sessions(db: Engine) -> None:  # S3.3
    found = counters(db)
    assert [found.count_turn(IP) for _ in range(61)] == [True] * 60 + [False]
    assert found.count_turn(OTHER) and not found.count_turn(IP)
    assert sorted(rows(db).values()) == [1, 60]  # a refused turn consumes nothing


def test_an_ip_gets_ten_conversations_a_day_with_cleared_cookies(db: Engine) -> None:  # S3.7
    found = counters(db)
    assert [found.count_create(session(n), IP) for n in range(11)] == [True] * 10 + [False]
    assert found.count_create(session(11), OTHER)
    assert sorted(rows(db).values()) == [1] * 12 + [10]


def test_a_refused_create_consumes_neither_counter(db: Engine) -> None:  # DD37
    found = counters(db, session_conversations_per_day=2, ip_conversations_per_day=2)
    assert found.count_create(session(0), IP) and found.count_create(session(1), IP)
    before = rows(db)
    assert not found.count_create(session(2), IP)  # the IP is full: the session is not counted
    assert rows(db) == before
    assert found.count_create(session(0), OTHER)
    before = rows(db)
    assert not found.count_create(session(0), "198.51.100.1")  # the session is full: no IP row
    assert rows(db) == before


@pytest.mark.parametrize("row_exists", [True, False])
def test_two_creates_at_the_limit_never_both_pass(
    db: Engine, engines: dict[str, Engine], row_exists: bool
) -> None:  # the row lock serializes them, and each sees the other's count
    found, won = counters(db, session_conversations_per_day=1 + row_exists), list[bool]()
    day = date(2026, 11, 27)
    key = {"day": day, "kind": SESSION_CONVERSATIONS, "subject": session(0)}
    if row_exists:  # one of two taken
        with engines["dale_owner"].begin() as conn:
            conn.execute(sa.insert(counter).values(**key, count=1))
    with engines["dale_owner"].connect() as holder:  # holds the row, or the new row's key
        if row_exists:
            holder.execute(sa.select(counter).with_for_update())
        else:
            holder.execute(sa.insert(counter).values(**key, count=1))
        threads = [
            threading.Thread(target=lambda ip=ip: won.append(found.count_create(session(0), ip)))
            for ip in (IP, OTHER)
        ]
        for thread in threads:
            thread.start()
        waiting_on_a_lock(2)  # both are inside their transaction, neither has decided
        holder.rollback()  # the new row never existed: both race to create it
    for thread in threads:
        thread.join(10)
    assert sorted(won) == [False, True]
    assert rows(db)[day, SESSION_CONVERSATIONS, session(0)] == 1 + row_exists
    ips = [kind for _, kind, _ in rows(db) if kind == IP_CONVERSATIONS]
    assert ips == [IP_CONVERSATIONS]  # the loser was refused at its session count: no IP row


@pytest.mark.parametrize("row_exists", [True, False])
def test_two_creates_racing_for_the_ip_row_roll_back_the_loser_session(
    db: Engine, engines: dict[str, Engine], row_exists: bool
) -> None:  # DD37: two sessions, one IP row at its limit; the loser counted its session first
    found, won = counters(db, ip_conversations_per_day=1 + row_exists), list[bool]()
    day = date(2026, 11, 27)
    subject = ip_subject(SECRET.encode(), day, IP)
    key = {"day": day, "kind": IP_CONVERSATIONS, "subject": subject}
    if row_exists:  # one of two taken
        with engines["dale_owner"].begin() as conn:
            conn.execute(sa.insert(counter).values(**key, count=1))
    with engines["dale_owner"].connect() as holder:  # holds the IP row, or the new row's key
        if row_exists:
            holder.execute(sa.select(counter).with_for_update())
        else:
            holder.execute(sa.insert(counter).values(**key, count=1))
        threads = [
            threading.Thread(target=lambda n=n: won.append(found.count_create(session(n), IP)))
            for n in (0, 1)
        ]
        for thread in threads:
            thread.start()
        waiting_on_a_lock(2)  # both hold a new session row and wait on the IP row
        holder.rollback()  # the new row never existed: both race to create it
    for thread in threads:
        thread.join(10)
    assert sorted(won) == [False, True]
    found_rows = rows(db)
    assert found_rows[day, IP_CONVERSATIONS, subject] == 1 + row_exists
    sessions = [
        count for (_, kind, _), count in found_rows.items() if kind == SESSION_CONVERSATIONS
    ]
    assert sessions == [1]  # the loser's session count, new row included, was rolled back


def test_an_ipv6_client_counts_by_its_64(db: Engine) -> None:  # log D70, S3.6
    found = counters(db)
    assert all(found.count_turn(NET) for _ in range(60))
    assert not found.count_turn(NEIGHBOUR) and found.count_turn(FOREIGN)
    assert all(found.count_create(session(n), NET) for n in range(10))
    assert not found.count_create(session(10), NEIGHBOUR)
    assert found.count_create(session(10), FOREIGN)
    assert found.count_turn(IP) and found.count_turn(OTHER)  # IPv4: the whole address
    key, day = SECRET.encode(), date(2026, 11, 27)
    assert ip_subject(key, day, NET) == ip_subject(key, day, NEIGHBOUR)
    assert len({ip_subject(key, day, ip) for ip in (NET, FOREIGN, IP, OTHER)}) == 4


def test_no_counter_row_holds_the_address_and_the_key_changes_by_day(db: Engine) -> None:  # S3.6
    clock = Frozen(MIDNIGHT - timedelta(seconds=1))  # 23:59:59 in Buenos Aires
    found = counters(db, clock)
    assert all(found.count_turn(IP) for _ in range(60)) and not found.count_turn(IP)
    assert found.count_turn(NET)
    assert found.count_create(session(0), IP) and found.count_create(session(0), NET)
    clock.at = MIDNIGHT  # a new day there: a new key, and the count starts again
    assert found.count_turn(IP)
    eve, day = date(2026, 11, 26), date(2026, 11, 27)
    subjects = {(d, kind): subject for d, kind, subject in rows(db)}
    assert subjects[eve, IP_TURNS] != subjects[day, IP_TURNS]
    assert {d for d, kind, _ in rows(db) if kind != IP_TURNS} == {eve}  # the creates' day too
    assert subjects[day, IP_TURNS] == ip_subject(SECRET.encode(), day, IP)
    daily = hmac.digest(SECRET.encode(), b"ip|2026-11-27", "sha256")
    assert ip_subject(SECRET.encode(), day, IP) == hmac.digest(daily, IP.encode(), "sha256")
    prefix = ipaddress.ip_network(f"{NET}/64", strict=False)
    clear = [IP.encode(), NET.encode(), str(prefix).encode(), prefix.network_address.packed[:8]]
    clear += [ipaddress.ip_address(IP).packed, b"2001:db8:1:2"]
    for _, _, subject in rows(db):
        assert len(subject) == 32 and not any(part in subject for part in clear)


def create(h: Host, n: int) -> httpx.Response:
    headers = {"origin": SITE, "content-type": "application/json", "cookie": f"{COOKIE}={token(n)}"}
    return h.http.post(
        "/v1/conversations", headers=headers, json={"notice_version": NOTICE.version}
    )


def served(db: Engine, demo: DemoSettings, *clients: Client, ip: str = IP) -> Host:
    """The demo host with its production counters, reached from `ip`."""
    h = host(db, *clients, counters=None, demo=demo)
    h.http = TestClient(h.http.app, SITE, client=(ip, 1))
    return h


def test_a_fourth_conversation_from_one_session_creates_no_visitor(demo_db: Engine) -> None:
    h = served(demo_db, DEMO, *(Client(HELLO) for _ in range(4)))  # S3.1, production counters
    assert [create(h, 0).status_code for _ in range(3)] == [201] * 3
    assert answer(create(h, 0)) == (429, "rate_limited")
    assert (len(visitors(demo_db)), len(h.built)) == (3, 3)
    assert create(h, 1).status_code == 201


def test_an_eleventh_conversation_from_one_ip_creates_no_visitor(demo_db: Engine) -> None:
    demo = replace(DEMO, ip_conversations_per_day=2)  # S3.7 through the host
    h = served(demo_db, demo, *(Client(HELLO) for _ in range(3)))
    assert [create(h, n).status_code for n in range(2)] == [201, 201]
    assert answer(create(h, 2)) == (429, "rate_limited")
    assert (len(visitors(demo_db)), len(h.built)) == (2, 2)


def test_a_turn_past_the_ip_limit_calls_no_model(demo_db: Engine) -> None:  # S3.3 through it
    first, second = Client(HELLO), Client(HELLO)
    h = served(demo_db, replace(DEMO, ip_turns_per_day=2), first, second)
    talks = [str(create(h, n).json()["conversation_id"]) for n in range(2)]
    assert [answer(say(h, talks[n], "hola", n)) for n in range(2)] == [(200, None)] * 2
    assert answer(say(h, talks[0], "hola")) == (429, "rate_limited")
    assert (first.sent, second.sent) == (1, 1)
    h.http = TestClient(h.http.app, SITE, client=(OTHER, 1))  # the owner on a new address
    assert answer(say(h, talks[0], "hola")) == (200, None)


class Split:
    """Creates on one store and turns on another."""

    def __init__(self, create: web_demo.Counters, turn: web_demo.Counters) -> None:
        self.create, self.turn = create, turn

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        return self.create.count_create(visitor)

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        return self.turn.count_turn(visitor)


def test_a_store_error_is_demo_paused_with_no_model_call(
    demo_db: Engine, engines: dict[str, Engine]
) -> None:  # S3.5: the read-only role has no USAGE on demo
    clock = FrozenClock(NOW)
    broken = web_demo.Limits(SqlCounters(engines["dale_verifier"], DEMO, clock))
    h = host(demo_db, Client(HELLO), counters=broken)
    response = create(h, 0)
    assert answer(response) == (503, "demo_paused")
    assert (visitors(demo_db), h.built, rows(demo_db)) == ([], [], {})
    model = Client(HELLO)
    good = web_demo.Limits(SqlCounters(demo_db, DEMO, clock))
    h = host(demo_db, model, counters=Split(good, broken))
    talk = str(create(h, 0).json()["conversation_id"])
    assert answer(say(h, talk, "hola")) == (503, "demo_paused") and model.sent == 0
