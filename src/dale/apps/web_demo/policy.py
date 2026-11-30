"""The demo's attempt gate and policy (DD26, O3-O5; log D89, D93, D94, D100, D118).

- **Gate** (O4, O5, DD27). Before every model attempt, retries included, the kill switch is
  read (unreadable is paused) and then the spend ledger reserves the worst case; a refusal
  sends nothing and the turn ends as `model_unavailable` (log D15). It is read on every
  attempt, never cached, so a pause between two calls of a turn stops the second (S5.3).
- **Policy** (design §4 step 6). `admit` answers `demo_paused` unless the scheduler thread is
  alive (design §6: a dead one would never sweep, beat or reset), the switch reads running and
  today's spend leaves room for the reference request; any failure is `demo_paused`. The
  answer is kept for `ADMIT_SECONDS` on a monotonic clock, under a lock, so any number of
  requests and probes cost at most one read a second (log D93). Step 8 (`count_create`,
  `count_turn`) asks `Counters`, in production the daily SQL counters: a refusal is
  `rate_limited`, a store error `demo_paused` (O3).
"""

import logging
import threading
import time
from collections.abc import Callable
from typing import Final, Protocol

from dale.apps.demo.ledger import quotes_statement
from dale.brain.application.model_port import (
    MODEL_SETTINGS,
    AttemptGate,
    AttemptTicket,
    ModelRequest,
    ModelSettings,
    Usage,
)
from dale.channels.web.demo import Visitor
from dale.channels.web.errors import WebErrorCode
from dale.shared.failure_log import fail_closed

ADMIT_SECONDS: Final = 1.0  # how long the step-6 answer is kept (log D93)
log = logging.getLogger("dale.apps.web_demo")  # the old module name: the log lines keep it


class Switch(Protocol):
    def paused(self) -> bool: ...  # true when unreadable (SqlControl)


class Ledger(AttemptGate, Protocol):
    def has_room(self, settings: ModelSettings, request: ModelRequest) -> bool: ...


class Counters(Protocol):
    """The daily counters (`dale.apps.demo.counters`): `True` counted, `False` at a limit; a
    store error raises."""

    def count_create(self, session_hash: bytes, ip: str) -> bool: ...

    def count_turn(self, ip: str) -> bool: ...


class Gate:
    """The demo's `AttemptGate`: the kill switch, then the spend ledger, on every attempt."""

    def __init__(self, switch: Switch, ledger: Ledger) -> None:
        self._switch, self._ledger = switch, ledger

    def admit(self, settings: ModelSettings, request: ModelRequest) -> AttemptTicket | None:
        if self._switch.paused():
            log.info("model attempt refused: the demo is paused")
            return None
        return self._ledger.admit(settings, request)

    def settle(self, ticket: AttemptTicket, usage: Usage | None) -> None:
        self._ledger.settle(ticket, usage)


class Policy:
    """The `DemoPolicy` of the web channel over the switch, the ledger and the counters. Step 8 is
    one call each: a refusal of the daily counters is `rate_limited`, and a store error raises,
    which the registry answers with `demo_paused` (O3 S3.5; log D89, D94, D100, D118)."""

    def __init__(
        self,
        switch: Switch,
        ledger: Ledger,
        reference: ModelRequest,
        counters: Counters,
        *,
        alive: Callable[[], bool],
        settings: ModelSettings = MODEL_SETTINGS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._switch, self._ledger, self._reference = switch, ledger, reference
        self._counters, self._settings, self._monotonic = counters, settings, monotonic
        self._alive = alive  # the scheduler thread's (design §6)
        self._lock = threading.Lock()
        self._kept: tuple[float, WebErrorCode | None] | None = None  # when read, and the answer

    def admit(self) -> WebErrorCode | None:
        with self._lock:  # one read at a time, stamped after it: the others reuse its answer
            if self._kept is None or self._monotonic() - self._kept[0] >= ADMIT_SECONDS:
                answer = self._read()
                self._kept = self._monotonic(), answer
            return self._kept[1]

    def _read(self) -> WebErrorCode | None:
        try:  # the scheduler, then the switch: a paused demo reads no ledger
            if not self._alive() or self._switch.paused():
                return WebErrorCode.DEMO_PAUSED
            if not self._ledger.has_room(self._settings, self._reference):
                return WebErrorCode.DEMO_PAUSED
        except Exception as error:  # fail closed (O4, O5)
            fail_closed(
                log, "demo admit read failed", error, level=logging.WARNING, quotes=quotes_statement
            )
            return WebErrorCode.DEMO_PAUSED
        return None

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        counted = self._counters.count_create(visitor.session_hash, visitor.client_ip)
        return None if counted else WebErrorCode.RATE_LIMITED

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        return None if self._counters.count_turn(visitor.client_ip) else WebErrorCode.RATE_LIMITED
