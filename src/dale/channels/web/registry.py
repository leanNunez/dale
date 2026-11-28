"""The demo registry (W17, O2, O11; DD43; design §4; log D66, D72, D77-D83): many live
conversations, each owned by the session that created it, behind the `ConversationRegistry`
port.

- **Live cap.** A create above `live` (setting, default 10) answers `demo_busy` and ends nothing.
  A create reserves its slot before it builds, so builds in progress count against the cap.
- **Idle TTL.** A conversation with no request of its owner for `idle_ttl` seconds (setting,
  default 30 minutes) is ended: its id then answers `conversation_not_found` and its slot is
  free. The sweep runs on every create and lending, and on each scheduler tick (`sweep`; log
  D83).
- **Ownership.** The session hash alone owns a conversation, compared with `compare_digest`;
  the client address never takes part (log D66). Another session's id, and any id with no
  visitor (log D77), answers `conversation_not_found`. A new conversation from a session ends
  that session's earlier one once it is built, so a failed create keeps it (log D80).
- **Tombstones.** `end_all` (the nightly reset, O11) turns every live conversation into a
  tombstone that answers `demo_reset` to its owner and `conversation_not_found` to anyone else
  (log D81). The newest `TOMBSTONES` are kept until restart; the oldest goes first.

Locking: one mutex (a `Condition`, which slice 9c waits on) guards every table and counter here,
and no table is read or written outside it. It is never held while a conversation is lent (the
request runs with it free, so the conversation lock is never taken under it) nor while a backend
is built: `create` reserves a slot under it, builds outside it, then commits or releases the
slot under it (log D79).
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hmac import compare_digest
from typing import Final
from uuid import UUID, uuid4

from dale.channels.web.conversations import (
    PRESS_WAIT,
    Code,
    PressLocks,
    WebBackend,
    WebConversation,
)
from dale.channels.web.demo import Visitor
from dale.channels.web.errors import WebErrorCode

LIVE: Final = 10  # live conversations (W17 default)
IDLE_TTL: Final = 30 * 60.0  # seconds with no request of the owner (W17 default)
TOMBSTONES: Final = 10_000  # ids ended by a reset that still answer `demo_reset` (design §4)


@dataclass(slots=True)
class _Entry:
    conversation: WebConversation
    owner: bytes  # the session hash that created it
    last_seen: float  # the clock when the owner's last request was lent or ended, or the create


class DemoRegistry:
    def __init__(
        self,
        backend: Callable[[], WebBackend],
        clock: Callable[[], float] = time.monotonic,
        live: int = LIVE,
        idle_ttl: float = IDLE_TTL,
        tombstones: int = TOMBSTONES,
        ids: Callable[[], UUID] = uuid4,
        press_wait: float = PRESS_WAIT,
    ) -> None:
        self._backend, self._clock, self._ids, self._wait = backend, clock, ids, press_wait
        self._cap, self._ttl, self._keep = live, idle_ttl, tombstones
        self._mutex = threading.Condition(threading.Lock())
        self._live: dict[UUID, _Entry] = {}
        self._ended: dict[UUID, bytes] = {}  # tombstones in insertion order, with their owner
        self._building = 0  # creates holding a reserved slot

    def create(self, visitor: Visitor | None = None) -> WebConversation | Code:
        """A new conversation owned by `visitor`'s session, or the code refusing it. A backend
        that raises (`BackendUnavailableError` included) releases the slot and propagates."""
        if visitor is None:
            return WebErrorCode.INVALID_REQUEST
        with self._mutex:
            self._sweep()
            if len(self._live) + self._building >= self._cap:
                return WebErrorCode.DEMO_BUSY
            self._building += 1
        try:
            conversation = WebConversation(self._ids(), self._backend(), PressLocks(self._wait))
        except BaseException:
            with self._mutex:
                self._building -= 1
            raise
        with self._mutex:
            self._building -= 1
            for found in [i for i, e in self._live.items() if self._owns(e.owner, visitor)]:
                del self._live[found]  # the session's earlier one: now not found
            self._live[conversation.id] = _Entry(conversation, visitor.session_hash, self._clock())
        return conversation

    @contextmanager
    def using(
        self, conversation_id: UUID, visitor: Visitor | None = None
    ) -> Iterator[WebConversation | Code]:
        with self._mutex:
            found = self._admit(conversation_id, visitor)
        if not isinstance(found, _Entry):
            yield found
            return
        try:
            yield found.conversation  # the mutex is free while the request runs
        finally:
            with self._mutex:
                found.last_seen = self._clock()

    def sweep(self) -> None:
        """Ends every idle conversation (the scheduler tick, design §6)."""
        with self._mutex:
            self._sweep()

    def end_all(self) -> None:
        """Ends every live conversation, leaving tombstones (O11 step 3; slice 9c drains first)."""
        with self._mutex:
            for conversation_id, entry in self._live.items():
                self._ended[conversation_id] = entry.owner
            self._live.clear()
            while len(self._ended) > self._keep:
                del self._ended[next(iter(self._ended))]  # the oldest first

    def live(self) -> int:
        with self._mutex:
            self._sweep()
            return len(self._live)

    def _admit(self, conversation_id: UUID, visitor: Visitor | None) -> _Entry | Code:
        """Step 5 of design §4, under the mutex."""
        if visitor is None:
            return WebErrorCode.CONVERSATION_NOT_FOUND
        self._sweep()
        entry = self._live.get(conversation_id)
        if entry is not None and self._owns(entry.owner, visitor):
            entry.last_seen = self._clock()  # lending is a touch (log D83)
            return entry
        owner = self._ended.get(conversation_id)
        if owner is not None and self._owns(owner, visitor):
            return WebErrorCode.DEMO_RESET
        return WebErrorCode.CONVERSATION_NOT_FOUND

    def _sweep(self) -> None:
        """Under the mutex."""
        now = self._clock()
        for found in [i for i, e in self._live.items() if now - e.last_seen >= self._ttl]:
            del self._live[found]

    @staticmethod
    def _owns(owner: bytes, visitor: Visitor) -> bool:
        return compare_digest(owner, visitor.session_hash)
