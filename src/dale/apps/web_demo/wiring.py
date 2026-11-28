"""The demo registry's wiring over Postgres (DD26, W14, O9; log D89, D93, D94, D102-D105):
`dale.apps.web` hands demo mode to `registry`, which builds a `DemoRegistry`, never an
`InMemoryRegistry` (log D78, D100).

- **Visitor backends** (W14, S14.3, S14.5). Each conversation's build creates a new visitor
  customer from the template and composes over it. A visitor that cannot be created raises
  `BackendUnavailableError` with its code: the envelope, no conversation, and no other
  customer bound. The verifier's run scope is unchanged (R11).
- **Transcripts** (O9, DD40; log D102, D103). `Transcripts`, the channel's `TranscriptSink`,
  writes each event as sent, one `usage` row per model call priced by `cost_micros` and the
  reply's `error` code; `failures` is for the heartbeat (slice 12a). `cost_of` prices a request's
  calls the same way for its log line (log D105).
"""

import dataclasses
import threading
import time
from collections.abc import Callable, Sequence
from functools import partial
from uuid import UUID

import sqlalchemy as sa

from dale.apps.compose import ChannelBackend, Verifier, compose_for
from dale.apps.demo.control import SqlControl
from dale.apps.demo.counters import SqlCounters
from dale.apps.demo.ledger import SqlSpendLedger
from dale.apps.demo.prices import PRICES
from dale.apps.demo.settings import DemoSettings
from dale.apps.demo.spend import cost_micros, reference_request
from dale.apps.demo.transcripts import Row, SqlTranscripts
from dale.apps.web_demo.policy import Counters, Gate, Policy
from dale.brain.application.model_port import (
    MODEL_SETTINGS,
    AttemptGate,
    ModelPort,
    ModelSettings,
    Usage,
)
from dale.brain.infrastructure.anthropic_model import AnthropicModel
from dale.channels.web.contract import ResponseEnvelope
from dale.channels.web.conversations import BackendUnavailableError, WebBackend
from dale.channels.web.registry import DemoRegistry
from dale.erp_sim.infrastructure.facade import SqlVisitorCustomers
from dale.erp_sim.infrastructure.seed.el_hornero import SLUG
from dale.erp_sim.public import SessionCustomer, VisitorCustomers
from dale.shared.clock import Clock
from dale.shared.errors import Failure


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
    counted = SqlCounters(engine, demo, clock) if counters is None else counters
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
