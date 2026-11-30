"""The demo registry (W17, O2, O3, O11; DD43; design §4; log D66, D72, D77-D91): many live
conversations, each owned by the session that created it, behind the `ConversationRegistry`
port.

- **Live cap.** A create above `live` (setting, default 10) answers `demo_busy` and ends nothing.
  A create reserves its slot before it builds, so builds in progress count against the cap.
- **Idle TTL.** A conversation with no request of its owner for `idle_ttl` seconds (setting,
  default 30 minutes) is ended: its id then answers `conversation_not_found` and its slot is
  free. The sweep runs on every create and lending, and on each scheduler tick (`sweep`; log
  D83).
- **Lifetime** (log D123). Only a turn or a press its hook admits touches a conversation, and
  `lifetime` seconds after its create (setting, default 120 minutes) it is ended all the same.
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
- **Policy** (design §4 steps 6 and 8; log D78, D88, D89). `DemoPolicy.admit` (the control
  state, the scheduler, the spend room) is read before every request and create, and its answer
  counts after step 5, so a foreign probe still learns nothing; a create then checks the cap,
  reserves its slot and asks `count_create` last, releasing the slot when it refuses. A policy
  that raises is `demo_paused` (fail closed).
- **Turns** (design §4 steps 7 and 8 of a turn; log D78, D91). Each demo conversation gets an
  `admit` hook (`_Turns`) that its turns enter under the conversation lock: the turn limit
  (`conversation_turns`), one of `concurrent_turns` slots shared by the registry, taken without
  waiting, then `count_turn` for the visitor making the request, which `using` hands to the hook
  (`_REQUESTER`), not the one that created the conversation (O3 S3.3; log D91).
- **Presses** (O3 S3.8, S3.9; log D111, D119, D120). Each demo conversation also gets a `counted`
  hook (`_Presses`) that every press enters first, before its press lock, its replay or the
  brain: past `conversation_presses` (setting, default 20) it answers `rate_limited`, so the
  press confirms nothing, spawns no verifier and writes no row (the route's `REFUSED`). Every
  press counts, a replay and a busy one included. The count is read and grown under the mutex,
  in a hold of its own with nothing else held. A conversation with the hook runs no verifier for
  a press of an id that is not pending (W13 in demo mode). Presses take no turn slot and no
  daily counter (O5).
- **Tombstones.** `end_all` (the nightly reset, O11) turns every live conversation into a
  tombstone that answers `demo_reset` to its owner and `conversation_not_found` to anyone else
  (log D81). The newest `TOMBSTONES` are kept until restart; the oldest goes first.

Locking: one mutex (a `Condition`, which `wait_idle` waits on) guards every table, counter and
the drain flag, and none is read or written outside it. Admission checks the flag and counts the
request in one hold, and a create commits in the hold that uncounts its build, so nothing slips
past `begin_drain` and `wait_idle` never returns true before a pending build is live (log D87).
`Hooks` names those holds for a test to stop at (log D111, D116); production never does.
It is never held while a conversation is lent (the request runs with it free, so the
conversation lock is never taken under it), while the policy reads (a database round trip in
production), nor while a backend is built: `create` reserves a slot under it, counts and builds
outside it, then commits or releases the slot under it (log D79, D88).
"""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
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
from dale.channels.web.demo import DemoPolicy, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.shared.failure_log import fail_closed

TOMBSTONES: Final = 10_000  # ids ended by a reset that still answer `demo_reset` (design §4)
log = logging.getLogger(__name__)
_NOTHING: Final = nullcontext()  # one shared no-op: a point nobody holds costs one empty `with`


def _nothing() -> None:
    return None


@dataclass(frozen=True, slots=True)
class Hooks:
    """The named points of the registry's holds, for a test to hold (log D111, D116). In
    production every one is a no-op. `admit`, `commit` and `end` wrap the hold of the mutex they
    name as one `with hook, mutex:`, so the hook is entered with the mutex free just before the
    hold and exited with it free just after it; a test that stops there sees the registry as
    another thread would, and a hold that a change splits in two exits the hook between them.

    - `admit`: the hold that admits a request (`using`, design §4 steps 5 and 6) or a create
      (the drain flag, the sweep and the cap), counting what it admits.
    - `commit`: the hold of a create that uncounts its build and makes the conversation live.
    - `end`: the hold that ends a request, uncounting it.
    - `waiting`: called under the mutex each time `wait_idle` finds work in flight, right before
      it waits; the mutex is free only once the waiter waits, so a test that has seen the call
      can end the last request knowing the waiter is awake for it."""

    admit: AbstractContextManager[None] = _NOTHING
    commit: AbstractContextManager[None] = _NOTHING
    end: AbstractContextManager[None] = _NOTHING
    waiting: Callable[[], None] = _nothing


NO_HOOKS: Final = Hooks()
# The visitor of the request `using` has admitted on this thread: `_Turns` counts its address,
# not the creator's (log D91). A thread, or a task, that runs a request has its own value.
_REQUESTER: ContextVar["_Request | None"] = ContextVar("demo_requester", default=None)


@dataclass(slots=True)
class _Entry:
    conversation: WebConversation
    owner: bytes  # the session hash that created it
    born: float  # the clock when its create committed (the lifetime, log D123)
    last_seen: float  # the clock when its last admitted request ended, or the create
    in_flight: int = 0  # its requests lent and not yet ended


@dataclass(slots=True)
class _Request:
    visitor: Visitor
    admitted: bool = False  # set by a hook that let a turn or a press on (log D123)


class DemoRegistry:
    def __init__(
        self,
        backend: Callable[[], WebBackend],
        policy: DemoPolicy,
        clock: Callable[[], float] = time.monotonic,
        tombstones: int = TOMBSTONES,
        ids: Callable[[], UUID] = uuid4,
        press_wait: float = PRESS_WAIT,
        hooks: Hooks = NO_HOOKS,
        *,
        live: int,
        idle_ttl: float,
        lifetime: float,
        concurrent_turns: int,
        conversation_turns: int,
        conversation_presses: int,
    ) -> None:
        self._backend, self._clock, self._ids, self._wait = backend, clock, ids, press_wait
        self._policy, self._turn_limit, self._hooks = policy, conversation_turns, hooks
        self._press_limit, self._lifetime = conversation_presses, lifetime
        self._slots = threading.BoundedSemaphore(concurrent_turns)  # turns running, registry-wide
        self._cap, self._ttl, self._keep = live, idle_ttl, tombstones
        self._mutex = threading.Condition(threading.Lock())
        self._live: dict[UUID, _Entry] = {}
        self._ended: dict[UUID, bytes] = {}  # tombstones in insertion order, with their owner
        self._building = 0  # creates holding a reserved slot, in flight for their whole build
        self._requests = 0  # requests lent and not yet ended, on any conversation
        self._draining = False

    def create(self, visitor: Visitor | None = None) -> WebConversation | Code:
        """A new conversation owned by `visitor`'s session, or the code refusing it: design §4
        steps 6 (the policy, then the drain flag), 7 (the cap, reserving a slot), 8 (the daily
        counters, last) and 9 (the build). A refusal or a raise after the reservation releases
        the slot; a backend that raises (`BackendUnavailableError` included) propagates."""
        if visitor is None:
            return WebErrorCode.INVALID_REQUEST
        if (refused := self._ask(self._policy.admit)) is not None:  # 6, with the mutex free
            return refused
        with self._hooks.admit, self._mutex:
            if self._draining:
                return WebErrorCode.DEMO_PAUSED
            self._sweep()
            if len(self._live) + self._building >= self._cap:  # 7
                return WebErrorCode.DEMO_BUSY
            self._building += 1
        try:
            refused = self._ask(lambda: self._policy.count_create(visitor))  # 8, mutex free
            if refused is None:  # 9
                turns = _Turns(self._turn_limit, self._slots, self._count_turn)
                presses = _Presses(self._press_limit, self._mutex)
                conversation = WebConversation(
                    self._ids(), self._backend(), PressLocks(self._wait), turns.admit, presses.count
                )
        except BaseException:
            self._release()
            raise
        if refused is not None:
            self._release()
            return refused
        with self._hooks.commit, self._mutex:  # the hold that uncounts it, so a drain sees it live
            self._building -= 1
            self._mutex.notify_all()
            for found in [i for i, e in self._live.items() if self._owns(e.owner, visitor)]:
                del self._live[found]  # the session's earlier one: now not found
            now = self._clock()
            self._live[conversation.id] = _Entry(conversation, visitor.session_hash, now, now)
        return conversation

    @contextmanager
    def using(
        self, conversation_id: UUID, visitor: Visitor | None = None
    ) -> Iterator[WebConversation | Code]:
        # Step 6's read runs before the hold, with the mutex free; its answer counts only once
        # step 5 has passed, so step 5's answers come first (log D86, D88).
        policy = None if visitor is None else self._ask(self._policy.admit)
        with self._hooks.admit, self._mutex:
            found = self._admit(conversation_id, visitor, policy)
        if not isinstance(found, _Entry):
            yield found
            return
        assert visitor is not None  # an entry is lent only to a visitor
        requester = _REQUESTER.set(request := _Request(visitor))
        try:
            yield found.conversation  # the mutex is free while the request runs
        finally:
            _REQUESTER.reset(requester)
            with self._hooks.end, self._mutex:
                found.in_flight -= 1  # uncount first: a raising clock must not leave it counted
                self._requests -= 1
                self._mutex.notify_all()
                found.last_seen = self._clock() if request.admitted else found.last_seen  # D123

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
            return self._mutex.wait_for(self._idle, timeout)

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

    def in_flight(self) -> int:
        """The requests and builds in flight now, for the heartbeat (design §6)."""
        with self._mutex:
            return self._requests + self._building

    def _admit(
        self, conversation_id: UUID, visitor: Visitor | None, policy: Code | None
    ) -> _Entry | Code:
        """Steps 5 and 6 (the policy's answer, then the drain flag) of design §4, under the
        mutex; counts what it lends."""
        if visitor is None:
            return WebErrorCode.CONVERSATION_NOT_FOUND
        self._sweep()
        entry = self._live.get(conversation_id)
        if entry is not None and self._owns(entry.owner, visitor):
            if policy is not None:  # a refused request touches nothing and counts nothing
                return policy
            if self._draining:  # step 6, in the same hold that counts the request
                return WebErrorCode.DEMO_PAUSED
            entry.in_flight += 1
            self._requests += 1
            return entry
        owner = self._ended.get(conversation_id)
        if owner is not None and self._owns(owner, visitor):
            return WebErrorCode.DEMO_RESET
        return WebErrorCode.CONVERSATION_NOT_FOUND

    def _ask(self, check: Callable[[], WebErrorCode | None]) -> WebErrorCode | None:
        """A policy check, called with the mutex free. A raise is a state that cannot be read:
        `demo_paused`, fail closed (O3, O5; log D89)."""
        try:
            return check()
        except Exception as error:
            # the policy reads with the visitor's address and session hash: the class only
            fail_closed(
                log, "demo policy check failed", error, level=logging.WARNING, class_only=True
            )
            return WebErrorCode.DEMO_PAUSED

    def _count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        return self._ask(partial(self._policy.count_turn, visitor))

    def _idle(self) -> bool:
        """Under the mutex: whether nothing is in flight; when something is, `waiting` is told."""
        if self._requests + self._building == 0:
            return True
        self._hooks.waiting()
        return False

    def _release(self) -> None:
        """Frees a reserved slot that will not commit, waking a `wait_idle`."""
        with self._mutex:
            self._building -= 1
            self._mutex.notify_all()

    def _sweep(self) -> None:
        """Under the mutex."""
        now = self._clock()
        for found in [
            i for i, e in self._live.items() if not e.in_flight and self._expired(e, now)
        ]:
            del self._live[found]  # never one with a request in flight (S17.5)

    def _expired(self, entry: _Entry, now: float) -> bool:
        return now - entry.last_seen >= self._ttl or now - entry.born >= self._lifetime

    @staticmethod
    def _owns(owner: bytes, visitor: Visitor) -> bool:
        return compare_digest(owner, visitor.session_hash)


class _Turns:
    """The `admit` hook of one demo conversation (design §4 steps 7 and 8 of a turn; log D78,
    D91). `WebConversation.turn` enters it under the conversation lock, so its count needs no
    other lock, and before the backend. In order: the conversation's turn limit
    (`rate_limited`), a turn slot of the registry taken without waiting (`demo_busy`), then the
    policy's turn counter for the visitor making the request, read from `_REQUESTER` so the
    day's IP count follows the address that turns, whoever created the conversation (O3 S3.3;
    `rate_limited`, or `demo_paused` when it raises); only then does the count grow. A turn with
    no requester cannot come through the routes and is `demo_paused`, fail closed. The slot is
    released in `finally`, whatever the turn does."""

    def __init__(
        self,
        limit: int,
        slots: threading.BoundedSemaphore,
        count: Callable[[Visitor], WebErrorCode | None],
    ) -> None:
        self._limit, self._slots, self._count, self.taken = limit, slots, count, 0

    @contextmanager
    def admit(self) -> Iterator[Code | None]:
        if self.taken >= self._limit:
            yield WebErrorCode.RATE_LIMITED
            return
        if not self._slots.acquire(blocking=False):
            yield WebErrorCode.DEMO_BUSY
            return
        try:
            requester = _REQUESTER.get()
            refused: Code | None = None
            if requester is None:
                log.warning("demo turn refused: no requester")
                refused = WebErrorCode.DEMO_PAUSED
            else:
                refused = self._count(requester.visitor)
                requester.admitted = refused is None
            if refused is None:
                self.taken += 1
            yield refused
        finally:
            self._slots.release()


class _Presses:
    """The `counted` hook of one demo conversation (O3 S3.8; log D119): `count` answers
    `rate_limited` once `limit` presses have been counted, else counts this one. It holds the
    registry's mutex for the check and the count only, so two presses of one conversation at once
    (one waiting on the other) never both take the last press."""

    def __init__(self, limit: int, mutex: threading.Condition) -> None:
        self._limit, self._mutex, self.taken = limit, mutex, 0

    def count(self) -> Code | None:
        with self._mutex:
            if self.taken >= self._limit:
                return WebErrorCode.RATE_LIMITED
            self.taken += 1
            if (requester := _REQUESTER.get()) is not None:
                requester.admitted = True  # counted, even if it then finds a press running
            return None
