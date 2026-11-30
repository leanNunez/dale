"""The demo's transcripts in SQL (O9, DD40; design §5, §7; log D102, D103): one `demo.transcript`
head row per conversation and its `demo.transcript_event` rows, each write one transaction on the
app engine, under its statement timeout. The rows hold only the plain JSON bodies the web adapter
hands over; nothing about the request reaches this module (S9.2). `seq` comes from one counter of
this process, taken under a lock: two writes at once for one conversation (a press and the press
that waited on it) never share a number, and the conversations do not outlive the host (B54), so
a key never repeats. Numbers rise within a conversation but are not consecutive.
"""

import itertools
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa

from dale.apps.demo.counters import purge_counters
from dale.apps.demo.tables import transcript, transcript_event
from dale.shared.clock import Clock

type Row = tuple[str, Mapping[str, Any]]  # a kind of `EVENT_KINDS` and its JSON body
BATCH = 20  # expired transcripts per purge transaction: 10,000 events at the default cap (D148)


class Purged(NamedTuple):
    """How many rows a purge deleted; counts only, never a value from a row."""

    transcripts: int
    events: int
    counters: int = 0


class SqlTranscripts:
    def __init__(self, engine: sa.Engine, clock: Clock) -> None:
        self._engine, self._clock = engine, clock
        self._seq, self._lock = itertools.count(1), threading.Lock()

    def open(
        self, ref: UUID, session_hash: bytes, notice_version: int, brain_conversation_id: UUID
    ) -> None:
        head = {"conversation_ref": ref, "session_hash": session_hash}
        head |= {"notice_version": notice_version, "brain_conversation_id": brain_conversation_id}
        with self._engine.begin() as conn:
            conn.execute(sa.insert(transcript).values(**head, started_at=self._clock.now()))

    def add(self, ref: UUID, rows: Sequence[Row]) -> None:
        if not rows:
            return
        with self._lock:
            numbers = [next(self._seq) for _ in rows]
        now = self._clock.now()
        values = [
            {"conversation_ref": ref, "seq": seq, "kind": kind, "body": dict(body), "at": now}
            for seq, (kind, body) in zip(numbers, rows, strict=True)
        ]
        with self._engine.begin() as conn:
            conn.execute(sa.insert(transcript_event), values)


def purge_conversation(engine: sa.Engine, ref: UUID) -> Purged:
    """Delete one conversation's rows (S9.4, S9.6), the head and its events in one transaction."""
    with engine.begin() as conn:
        return _purge(conn, transcript.c.conversation_ref == ref)


def purge_expired(
    engine: sa.Engine,
    clock: Clock,
    retention_days: int,
    *,
    batch: int = BATCH,
    stopped: Callable[[], bool] = lambda: False,
) -> Purged:
    """Delete the transcripts that started strictly more than `retention_days` days ago (S9.3:
    exactly that age is kept; log D141), `batch` heads and their events per transaction, so a
    backlog never meets the statement timeout at once and what went stays gone if a later batch
    fails; then the daily counters older than `KEPT_DAYS` business days in a transaction of their
    own, so a counter failure cannot bring a transcript back (log D148). `stopped` is asked after
    each batch: the host's stop ends the batches there (the next start purges the rest)."""
    cutoff = clock.now() - timedelta(days=retention_days)
    oldest = sa.select(transcript.c.conversation_ref).where(transcript.c.started_at < cutoff)
    heads = events = 0
    while True:
        with engine.begin() as conn:
            refs = conn.execute(oldest.limit(batch)).scalars().all()
            some = _purge(conn, transcript.c.conversation_ref.in_(refs))
        heads, events = heads + some.transcripts, events + some.events
        if len(refs) < batch or stopped():
            break
    with engine.begin() as conn:
        return Purged(heads, events, purge_counters(conn, clock))


def _purge(conn: sa.Connection, which: sa.ColumnElement[bool]) -> Purged:
    """The events first, by the heads `which` selects, then the heads: the cascade is a backstop."""
    refs = sa.select(transcript.c.conversation_ref).where(which)
    events = conn.execute(
        sa.delete(transcript_event).where(transcript_event.c.conversation_ref.in_(refs))
    ).rowcount
    return Purged(conn.execute(sa.delete(transcript).where(which)).rowcount, events)
