"""The daily limits of demo mode on `demo.counter` (O3, DD37; log D17, D70, D99), step 8 of
design §4, which runs last, so a request refused earlier counts nothing.

- `count_create` counts a conversation for its session and for its IP in one transaction: when
  either is at its limit the transaction rolls back, so a refusal consumes neither (DD37).
- `count_turn` counts a turn for the IP of the visitor making it (log D91).

Each count is one `INSERT ... ON CONFLICT DO UPDATE ... WHERE count < limit RETURNING`: the row
lock serializes concurrent requests and each sees the other's count, so two requests at the
limit never both pass; no row returned is a refusal. The locks are taken session first, then IP,
so two creates cannot deadlock. A store error raises, and the web registry answers it with
`demo_paused` (fail closed, O3 S3.5; log D89).

A day is the Buenos Aires calendar day of the clock, as for the spend ledger. A session's subject
is its keyed hash; an IP's is `HMAC(HMAC(secret, "ip|" + day), bucket)`, so the key changes every
day and no row holds an address or a prefix in clear (S3.6). The bucket is an IPv4 address whole
and an IPv6 address's /64 (log D70); an IPv4-mapped IPv6 address is the IPv4 address it carries."""

import hmac
import ipaddress
from datetime import date, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from dale.apps.demo.day import day_of
from dale.apps.demo.settings import DemoSettings
from dale.apps.demo.tables import counter
from dale.shared.clock import Clock

SESSION_CONVERSATIONS, IP_CONVERSATIONS = "session_conversations", "ip_conversations"
IP_TURNS = "ip_turns"
KEPT_DAYS = 2  # rows older than this many business days are useless and are purged (log D142)


def ip_bucket(ip: str) -> str:
    """The address the IP limits count: an IPv4 address whole (an IPv4-mapped IPv6 address as the
    IPv4 address it carries, whatever the caller canonicalised), an IPv6 address's /64."""
    address = ipaddress.ip_address(ip)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def ip_subject(secret: bytes, day: date, ip: str) -> bytes:
    daily = hmac.digest(secret, b"ip|" + day.isoformat().encode(), "sha256")
    return hmac.digest(daily, ip_bucket(ip).encode(), "sha256")


class SqlCounters:
    def __init__(self, engine: sa.Engine, demo: DemoSettings, clock: Clock) -> None:
        self._engine, self._demo, self._clock = engine, demo, clock

    def count_create(self, session_hash: bytes, ip: str) -> bool:
        day, demo = day_of(self._clock.now()), self._demo
        counts = [
            (SESSION_CONVERSATIONS, session_hash, demo.session_conversations_per_day),
            (IP_CONVERSATIONS, self._ip(day, ip), demo.ip_conversations_per_day),
        ]
        with self._engine.connect() as conn, conn.begin() as transaction:
            for kind, subject, limit in counts:
                if conn.execute(_count(day, kind, subject, limit)).scalar() is None:
                    transaction.rollback()  # neither count is kept
                    return False
        return True

    def count_turn(self, ip: str) -> bool:
        day = day_of(self._clock.now())
        statement = _count(day, IP_TURNS, self._ip(day, ip), self._demo.ip_turns_per_day)
        with self._engine.begin() as conn:
            return conn.execute(statement).scalar() is not None

    def _ip(self, day: date, ip: str) -> bytes:
        return ip_subject(self._demo.session_secret, day, ip)


def _count(day: date, kind: str, subject: bytes, limit: int) -> sa.Executable:
    """One more on the day's row while it is below the limit; a new row starts at 1 (every limit
    is at least 1, the settings' minimum)."""
    count = counter.c.count
    statement = insert(counter).values(day=day, kind=kind, subject=subject, count=1)
    return statement.on_conflict_do_update(
        index_elements=[counter.c.day, counter.c.kind, counter.c.subject],
        set_={"count": count + 1},
        where=count < limit,
    ).returning(count)


def purge_counters(conn: sa.Connection, clock: Clock) -> int:
    """Delete the rows of a day more than `KEPT_DAYS` business days ago; how many went."""
    cutoff = day_of(clock.now()) - timedelta(days=KEPT_DAYS)
    return conn.execute(sa.delete(counter).where(counter.c.day < cutoff)).rowcount
