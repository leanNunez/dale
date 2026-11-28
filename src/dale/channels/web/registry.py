"""The demo registry (W17, O2, O11; DD43; design §4; log D66, D72, D77-D83, D85-D87): many live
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
- **In flight.** A request counts from its admission until `using` exits, also on an exception,
  and a create counts for its whole build (its reserved slot). The sweep skips a conversation
  with a request in flight (S17.5); the registry-wide count still holds a request whose
  conversation has ended.
- **Drain** (the nightly reset, O11, design §6). After `begin_drain`, every request and create
  admitted is refused with `demo_paused` (step 6 of design §4, after step 5, so a tombstone still
  answers `demo_reset` and another session's id `conversation_not_found`; log D86) until
  `reopen`. `wait_idle` waits until nothing is in flight; `end_all` refuses unless a drain is in
  progress and nothing is in flight, so no reseed can follow it under a live request (log D85).
- **Tombstones.** `end_all` (the nightly reset, O11) turns every live conversation into a
  tombstone that answers `demo_reset` to its owner and `conversation_not_found` to anyone else
  (log D81). The newest `TOMBSTONES` are kept until restart; the oldest goes first.

Locking: one mutex (a `Condition`, which `wait_idle` waits on) guards every table, counter and
the drain flag, and none is read or written outside it. Admission checks the flag and counts the
request in one hold, and a create commits in the hold that uncounts its build, so nothing slips
past `begin_drain` and `wait_idle` never returns true before a pending build is live (log D87).
It is never held while a conversation is lent (the request runs with it free, so the
conversation lock is never taken under it) nor while a backend is built: `create` reserves a
slot under it, builds outside it, then commits or releases the slot under it (log D79).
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
    in_flight: int = 0  # its requests lent and not yet ended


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
        self._building = 0  # creates holding a reserved slot, in flight for their whole build
        self._requests = 0  # requests lent and not yet ended, on any conversation
        self._draining = False

    def create(self, visitor: Visitor | None = None) -> WebConversation | Code:
        """A new conversation owned by `visitor`'s session, or the code refusing it. A backend
        that raises (`BackendUnavailableError` included) releases the slot and propagates."""
        if visitor is None:
            return WebErrorCode.INVALID_REQUEST
        with self._mutex:
            if self._draining:
                return WebErrorCode.DEMO_PAUSED
            self._sweep()
            if len(self._live) + self._building >= self._cap:
                return WebErrorCode.DEMO_BUSY
            self._building += 1
        try:
            conversation = WebConversation(self._ids(), self._backend(), PressLocks(self._wait))
        except BaseException:
            with self._mutex:
                self._building -= 1
                self._mutex.notify_all()
            raise
        with self._mutex:  # commits in the same hold that uncounts it, so a drain sees it live
            self._building -= 1
            self._mutex.notify_all()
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
                found.in_flight -= 1  # uncount first: a raising clock must not leave it counted
                self._requests -= 1
                self._mutex.notify_all()
                found.last_seen = self._clock()

    def sweep(self) -> None:
        """Ends every idle conversation (the scheduler tick, design §6)."""
        with self._mutex:
            self._sweep()

    def begin_drain(self) -> None:
        """Refuses every request and create admitted from now on with `demo_paused`."""
        with self._mutex:
            self._draining = True

    def wait_idle(self, timeout: float) -> bool:
        """True once no request or build is in flight, false when `timeout` seconds pass first.
        `timeout` must be finite (`Condition.wait_for` rejects infinity)."""
        with self._mutex:
            return self._mutex.wait_for(lambda: self._requests + self._building == 0, timeout)

    def reopen(self) -> None:
        """Admits requests again, after a reset or a drain that timed out."""
        with self._mutex:
            self._draining = False

    def end_all(self) -> None:
        """Ends every live conversation, leaving tombstones (O11 step 3). Raises `RuntimeError`
        and ends nothing unless a drain is in progress and nothing is in flight (log D85)."""
        with self._mutex:
            if not self._draining or self._requests + self._building:
                raise RuntimeError("end_all needs a drain with nothing in flight")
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
        """Steps 5 and 6 (the drain flag) of design §4, under the mutex; counts what it lends."""
        if visitor is None:
            return WebErrorCode.CONVERSATION_NOT_FOUND
        self._sweep()
        entry = self._live.get(conversation_id)
        if entry is not None and self._owns(entry.owner, visitor):
            if self._draining:  # step 6, in the same hold that counts the request
                return WebErrorCode.DEMO_PAUSED
            entry.last_seen = self._clock()  # lending is a touch (log D83)
            entry.in_flight += 1
            self._requests += 1
            return entry
        owner = self._ended.get(conversation_id)
        if owner is not None and self._owns(owner, visitor):
            return WebErrorCode.DEMO_RESET
        return WebErrorCode.CONVERSATION_NOT_FOUND

    def _sweep(self) -> None:
        """Under the mutex."""
        now = self._clock()
        for found in [
            i for i, e in self._live.items() if not e.in_flight and now - e.last_seen >= self._ttl
        ]:
            del self._live[found]  # never one with a request in flight (S17.5)

    @staticmethod
    def _owns(owner: bytes, visitor: Visitor) -> bool:
        return compare_digest(owner, visitor.session_hash)
