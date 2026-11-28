"""The SQL spend ledger (DD27, O4); the arithmetic it reserves and settles is in
`dale.apps.demo.spend`.

`SqlSpendLedger` is the demo's `AttemptGate` (DD27, O4). `admit` reserves the worst case on the
Buenos Aires day's row of `demo.spend_day` in one conditional update, so two attempts can never
both take the last room, and opens a `demo.spend_request` row; `settle` replaces the reservation
with the cost of the usage, or keeps it when the usage is unknown (log D15). A crash between
the two keeps the reservation. Every failure to read or write refuses (fail closed); `settle`
never raises (log D29). One JSON log line per attempt: outcome, tokens, cost and times, never
any text of the request.
"""

import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from dale.apps.demo.day import day_of
from dale.apps.demo.prices import PRICES, ModelPrices
from dale.apps.demo.spend import cost_micros, reserve_micros
from dale.apps.demo.tables import TOKENS, SpendOutcome, spend_day, spend_request
from dale.brain.application.model_port import AttemptTicket, ModelRequest, ModelSettings, Usage
from dale.shared.clock import Clock
from dale.shared.failure_log import fail_closed

logger = logging.getLogger(__name__)


def quotes_statement(error: BaseException) -> bool:
    """Whether the error's text carries a statement and its parameters, which may be a customer's
    text or an address: the decision `fail_closed` takes from this app, which may import
    SQLAlchemy (log D114)."""
    return isinstance(error, sa.exc.StatementError)


@dataclass(frozen=True, slots=True)
class Reservation:
    """What `admit` reserved: a ticket's reference."""

    id: UUID
    day: date
    model: str
    reserved: int
    admitted_at: float  # monotonic seconds
    wait_ms: int  # how long `admit` took, waiting for the ledger included


class SqlSpendLedger:
    def __init__(
        self,
        engine: sa.Engine,
        cap_micros: int,
        clock: Clock,
        *,
        prices: Mapping[str, ModelPrices] = PRICES,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._engine, self._cap, self._clock = engine, cap_micros, clock
        self._prices, self._monotonic = prices, monotonic

    def admit(self, settings: ModelSettings, request: ModelRequest) -> AttemptTicket | None:
        started, model = self._monotonic(), settings.model
        if (prices := self._prices.get(model)) is None:
            _log(model, SpendOutcome.NO_PRICE)
            return None
        reserved = reserve_micros(request, settings.max_tokens, prices)
        now, row = self._clock.now(), uuid4()
        day, taken, outcome = day_of(now), None, SpendOutcome.REFUSED
        try:
            with self._engine.begin() as conn:
                taken = conn.execute(_reserve(day, reserved, self._cap)).scalar_one_or_none()
                if taken is not None:
                    conn.execute(_open(row, day, model, reserved, now))
        except Exception as error:  # fail closed whatever succeeded before (log D50)
            # The transaction rolled back, so nothing is reserved. A COMMIT error that arrives
            # after the server committed leaves an open reservation for an unsent attempt:
            # overcounted, never undercounted.
            taken, outcome = None, SpendOutcome.LEDGER_ERROR
            fail_closed(logger, "spend ledger admit failed", error, quotes=quotes_statement)
        wait = round((self._monotonic() - started) * 1000)
        if taken is None:
            _log(model, outcome, reserved_micros=reserved, wait_ms=wait)
            return None
        return AttemptTicket(Reservation(row, day, model, reserved, started, wait))

    def settle(self, ticket: AttemptTicket, usage: Usage | None) -> None:
        held = ticket.reference
        if not isinstance(held, Reservation):
            logger.error("spend ledger settle got a foreign ticket")
            _log(None, SpendOutcome.FOREIGN_TICKET, charged=False)
            return
        # unknown: the worst case, until the usage settles it
        cost, outcome, charged = held.reserved, SpendOutcome.UNKNOWN, True
        try:
            if usage is not None:
                cost, outcome = cost_micros(usage, self._prices[held.model]), SpendOutcome.SETTLED
            with self._engine.begin() as conn:
                closed = conn.execute(_close(held, cost, usage, outcome, self._clock.now()))
                if closed.scalar_one_or_none() is None:  # closed before: nothing charged now
                    cost, outcome, charged = 0, SpendOutcome.ALREADY_SETTLED, False
                else:
                    conn.execute(_replace(held, cost))
        except Exception as error:  # never raises (log D29): the reservation stays, overcounted
            outcome, charged = SpendOutcome.SETTLE_FAILED, False
            fail_closed(logger, "spend ledger settle failed", error, quotes=quotes_statement)
        elapsed = round((self._monotonic() - held.admitted_at) * 1000)
        times = {"wait_ms": held.wait_ms, "elapsed_ms": elapsed}
        money = {"reserved_micros": held.reserved, "cost_micros": cost, "charged": charged}
        _log(held.model, outcome, usage, **money, **times)

    def has_room(self, settings: ModelSettings, request: ModelRequest) -> bool:
        """Whether today's spend leaves room for this request; `False` when unreadable."""
        prices = self._prices.get(settings.model)
        if prices is None:
            return False
        reserved = reserve_micros(request, settings.max_tokens, prices)
        today = spend_day.c.day == day_of(self._clock.now())
        try:
            with self._engine.connect() as conn:
                spent = conn.scalar(sa.select(spend_day.c.committed_micros).where(today))
        except sa.exc.SQLAlchemyError as error:
            fail_closed(logger, "spend ledger read failed", error, quotes=quotes_statement)
            return False
        return (spent or 0) + reserved <= self._cap


def _reserve(day: date, reserved: int, cap: int) -> sa.Executable:
    """One statement: a new day starts at the reservation, an existing one takes it only while
    it fits. The row lock serializes concurrent attempts, and each sees the other's sum."""
    committed = spend_day.c.committed_micros
    fresh = sa.select(sa.literal(day, sa.Date), sa.literal(reserved, sa.BigInteger))
    statement = insert(spend_day).from_select(
        ["day", "committed_micros"], fresh.where(sa.literal(reserved) <= cap)
    )
    return statement.on_conflict_do_update(
        index_elements=[spend_day.c.day],
        set_={"committed_micros": committed + reserved},
        where=committed + reserved <= cap,
    ).returning(committed)


def _open(row: UUID, day: date, model: str, reserved: int, now: datetime) -> sa.Executable:
    values = {"id": row, "day": day, "model": model, "reserved_micros": reserved}
    return sa.insert(spend_request).values(**values, outcome=SpendOutcome.RESERVED, created_at=now)


def _close(
    held: Reservation, cost: int, usage: Usage | None, outcome: SpendOutcome, now: datetime
) -> sa.Executable:
    tokens = {name: getattr(usage, name) if usage else None for name in TOKENS}
    r = spend_request.c
    return (
        sa.update(spend_request)
        .where(r.id == held.id, r.settled_at.is_(None))  # settled once only
        .values(cost_micros=cost, outcome=outcome, settled_at=now, **tokens)
        .returning(r.id)
    )


def _replace(held: Reservation, cost: int) -> sa.Executable:
    committed = spend_day.c.committed_micros
    return (
        sa.update(spend_day)
        .where(spend_day.c.day == held.day)
        .values(committed_micros=committed - held.reserved + cost)
    )


def _log(
    model: str | None, outcome: SpendOutcome, usage: Usage | None = None, **fields: Any
) -> None:
    """The attempt's line: numbers and names only, never any text of the request. `charged`
    says whether this settle changed the day's total."""
    line: dict[str, Any] = {"event": "model_attempt", "model": model, "outcome": outcome}
    line |= {name: getattr(usage, name) if usage else None for name in TOKENS}
    logger.info(json.dumps(line | fields, sort_keys=True))
