"""Demo wiring for the web host (DD26, W14, O4, O5; log D89, D93, D94): `dale.apps.web` hands demo
mode to `registry`, which builds a `DemoRegistry`, never an `InMemoryRegistry` (log D78, D100).

- **Visitor backends** (W14, S14.3, S14.5). Each conversation's build creates a new visitor
  customer from the template and composes over it. A visitor that cannot be created raises
  `BackendUnavailableError` with its code: the envelope, no conversation, and no other
  customer bound. The verifier's run scope is unchanged (R11).
- **Gate** (O4, O5, DD27). Before every model attempt, retries included, the kill switch is
  read (unreadable is paused) and then `SqlSpendLedger` reserves the worst case; a refusal
  sends nothing and the turn ends as `model_unavailable` (log D15). It is read on every
  attempt, never cached, so a pause between two calls of a turn stops the second (S5.3).
- **Policy** (design §4 step 6). `admit` answers `demo_paused` unless the switch reads running
  and today's spend leaves room for the reference request; any failure is `demo_paused`. The
  answer is kept for `ADMIT_SECONDS` on a monotonic clock, under a lock, so any number of
  requests and probes cost at most one read a second (log D93). The scheduler's liveness joins
  it in slice 12a. Step 8 (`count_create`, `count_turn`) goes to `Counters`, in production
  `Limits` over the daily SQL counters: a refusal is `rate_limited`, a store error `demo_paused`
  (O3; log D94, D100).
- **Transcripts** (O9, DD40; log D102, D103). `Transcripts`, the channel's `TranscriptSink`,
  writes each event as sent, one `usage` row per model call priced by the ledger's `cost_micros`
  and the reply's `error` code; `failures` is for the heartbeat (slice 12a). `cost_of` prices a
  request's calls the same way for its log line (log D105).
- **Startup** (S14.6, S4.8). `settings_error` refuses a company other than El Hornero (the
  reseed removes only its visitors), a model with no runtime price and a retention other than
  the notice's; `template` refuses a template that names no active customer.
"""

import dataclasses
import logging
import threading
import time
from collections.abc import Callable, Sequence
from functools import partial
from typing import Final, Protocol
from uuid import UUID

import sqlalchemy as sa

from dale.apps.compose import ChannelBackend, Verifier, compose_for
from dale.apps.demo import settings as demo_settings
from dale.apps.demo.control import SqlControl
from dale.apps.demo.counters import SqlCounters
from dale.apps.demo.ledger import SqlSpendLedger, cost_micros, reference_request
from dale.apps.demo.prices import PRICES
from dale.apps.demo.settings import DemoSettings
from dale.apps.demo.transcripts import Row, SqlTranscripts
from dale.brain.application.model_port import (
    MODEL_SETTINGS,
    AttemptGate,
    AttemptTicket,
    ModelPort,
    ModelRequest,
    ModelSettings,
    Usage,
)
from dale.brain.infrastructure.anthropic_model import AnthropicModel
from dale.channels.web.contract import ResponseEnvelope
from dale.channels.web.conversations import BackendUnavailableError, WebBackend
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.registry import DemoRegistry
from dale.erp_sim.infrastructure.facade import SqlVisitorCustomers
from dale.erp_sim.infrastructure.seed.el_hornero import SLUG
from dale.erp_sim.public import ErpFacade, SessionCustomer, VisitorCustomers
from dale.shared.clock import Clock
from dale.shared.errors import ErrorCode, Failure, message_for

ADMIT_SECONDS: Final = 1.0  # how long the step-6 answer is kept (log D93)
RETENTION = demo_settings.COUNTS["retention_days"][0]
log = logging.getLogger(__name__)


class Switch(Protocol):
    def paused(self) -> bool: ...  # true when unreadable (SqlControl)


class Ledger(AttemptGate, Protocol):
    def has_room(self, settings: ModelSettings, request: ModelRequest) -> bool: ...


class Counters(Protocol):
    """Step 8 of design §4 (DD37): `Limits` over the SQL counters in production."""

    def count_create(self, visitor: Visitor) -> WebErrorCode | None: ...

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None: ...


class Store(Protocol):
    """The daily counters (`dale.apps.demo.counters`): `True` counted, `False` at a limit."""

    def count_create(self, session_hash: bytes, ip: str) -> bool: ...

    def count_turn(self, ip: str) -> bool: ...


class Limits:
    """`Counters` over the daily counters: a refusal is `rate_limited`, and a store error raises,
    which the registry answers with `demo_paused` (O3 S3.5; log D89, D100)."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        counted = self._store.count_create(visitor.session_hash, visitor.client_ip)
        return None if counted else WebErrorCode.RATE_LIMITED

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        return None if self._store.count_turn(visitor.client_ip) else WebErrorCode.RATE_LIMITED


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
    """The `DemoPolicy` of the web channel over the switch, the ledger and the counters."""

    def __init__(
        self,
        switch: Switch,
        ledger: Ledger,
        reference: ModelRequest,
        counters: Counters,
        *,
        settings: ModelSettings = MODEL_SETTINGS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._switch, self._ledger, self._reference = switch, ledger, reference
        self._counters, self._settings, self._monotonic = counters, settings, monotonic
        self._lock = threading.Lock()
        self._kept: tuple[float, WebErrorCode | None] | None = None  # when read, and the answer

    def admit(self) -> WebErrorCode | None:
        with self._lock:  # one read at a time, stamped after it: the others reuse its answer
            if self._kept is None or self._monotonic() - self._kept[0] >= ADMIT_SECONDS:
                answer = self._read()
                self._kept = self._monotonic(), answer
            return self._kept[1]

    def _read(self) -> WebErrorCode | None:
        try:  # the switch first: a paused demo reads no ledger
            if self._switch.paused() or not self._ledger.has_room(self._settings, self._reference):
                return WebErrorCode.DEMO_PAUSED
        except Exception as error:  # fail closed (O4, O5)
            log.warning("demo admit read failed: %s", type(error).__name__)
            return WebErrorCode.DEMO_PAUSED
        return None

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        return self._counters.count_create(visitor)

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        return self._counters.count_turn(visitor)


class Transcripts:
    """The `TranscriptSink` of demo mode. A raise reaches the route, which counts it here."""

    def __init__(self, store: SqlTranscripts, settings: ModelSettings = MODEL_SETTINGS) -> None:
        self._store, self._model, self._prices = store, settings.model, PRICES[settings.model]
        self._lock, self.failures = threading.Lock(), 0

    def opened(
        self, conversation_id: UUID, brain_id: UUID, session_hash: bytes, notice_version: int
    ) -> None:
        self._store.open(conversation_id, session_hash, notice_version, brain_id)

    def replied(
        self, ref: UUID, text: str | None, envelope: ResponseEnvelope, usage: Sequence[Usage]
    ) -> None:
        rows: list[Row] = [] if text is None else [("customer_text", {"text": text})]
        rows += [("event", event.model_dump(mode="json")) for event in envelope.events]
        rows += [("usage", self._usage(used)) for used in usage]
        if envelope.error is not None:
            rows.append(("error", {"code": envelope.error.code.value}))
        self._store.add(ref, rows)

    def failed(self) -> None:
        with self._lock:
            self.failures += 1

    def _usage(self, used: Usage) -> dict[str, object]:
        cost = cost_micros(used, self._prices)
        return {"model": self._model, **dataclasses.asdict(used), "cost_micros": cost}


def cost_of(usage: Sequence[Usage], settings: ModelSettings = MODEL_SETTINGS) -> int:
    """A request's model calls at the runtime price, for its log line (design §12)."""
    return sum(cost_micros(used, PRICES[settings.model]) for used in usage)


def settings_error(
    company: str, demo: DemoSettings, settings: ModelSettings = MODEL_SETTINGS
) -> str | None:
    """Why demo mode must not start, checked before any engine is built."""
    if company != SLUG:  # the reseed removes only El Hornero's visitors (review of slice 3)
        return f"DALE_WEB_COMPANY must be {SLUG} in demo mode"
    if settings.model not in PRICES:  # S4.8
        return "the configured model has no runtime price entry"
    if demo.retention_days != NOTICE.retention_days:  # the notice states the retention
        return f"{RETENTION} must be {NOTICE.retention_days}, the notice's retention"
    return None


def template(erp: ErpFacade, company: str, code: str) -> SessionCustomer | tuple[int, str]:
    """The template customer (S14.6), or the exit code and message."""
    found = erp.find_customer(company, code)
    if not isinstance(found, Failure):
        return found.value
    if found.code is ErrorCode.CUSTOMER_NOT_FOUND:
        return 2, f"{demo_settings.TEMPLATE} names no active customer"
    return 1, f"{found.code.value}: {message_for(found.code)}"


def visitor_backends(
    visitors: VisitorCustomers,
    company: str,
    template_code: str,
    compose: Callable[[SessionCustomer], WebBackend],
) -> Callable[[], WebBackend]:
    """A new visitor customer for each conversation, and no conversation without one (S14.5).
    A second code conflict raises `VisitorCodeConflictError`: `internal_error`, no conversation
    (log D32)."""

    def build() -> WebBackend:
        made = visitors.create_visitor(company, template_code)
        if isinstance(made, Failure):
            raise BackendUnavailableError(made.code)
        return compose(made.value)

    return build


def live_model(gate: AttemptGate) -> ModelPort:
    return AnthropicModel(gate=gate)


def registry(
    engine: sa.Engine,
    demo: DemoSettings,
    who: SessionCustomer,
    wrap: Callable[[ChannelBackend], WebBackend],
    verifier: Verifier,
    turn_seconds: float,
    clock: Clock,
    *,
    model: Callable[[AttemptGate], ModelPort] = live_model,
    counters: Counters | None = None,
    visitors: VisitorCustomers | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> DemoRegistry:
    """The demo registry for El Hornero. `who` is the template, resolved at startup: its company
    name sets the reference request. `wrap` is the host's `WebBackend` over a composed one.
    `counters` is the daily SQL counters unless a test passes its own."""
    switch = SqlControl(engine, clock)
    ledger = SqlSpendLedger(engine, demo.daily_cap_micros, clock, monotonic=monotonic)
    gate = Gate(switch, ledger)
    reference = reference_request(who.company_name)
    counted = Limits(SqlCounters(engine, demo, clock)) if counters is None else counters
    policy = Policy(switch, ledger, reference, counted, monotonic=monotonic)

    composed = partial(compose_for, engine, clock=clock, verifier=verifier, channel="web")

    def compose(visitor: SessionCustomer) -> WebBackend:
        return wrap(composed(visitor, lambda: model(gate), turn_seconds=turn_seconds))

    made = visitors or SqlVisitorCustomers(engine)
    return DemoRegistry(
        visitor_backends(made, SLUG, demo.template_customer, compose),
        policy,
        monotonic,
        live=demo.live_conversations,
        idle_ttl=demo.idle_ttl_minutes * 60.0,
        concurrent_turns=demo.concurrent_turns,
        conversation_turns=demo.conversation_turns,
    )
