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
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa

from dale.apps.demo.tables import transcript, transcript_event
from dale.shared.clock import Clock

type Row = tuple[str, Mapping[str, Any]]  # a kind of `EVENT_KINDS` and its JSON body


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
