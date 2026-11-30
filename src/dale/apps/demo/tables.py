"""Tables of the `demo` schema (design §5, DD33). Migration 0006 creates them and grants them
table by table; this is the query model, and `alembic check` compares the two.

Nothing here belongs to a company or references `erp` or `brain`, so the reseed never reaches
it (O11): the control row, the spend ledger, the counters and the transcripts survive a reset.
Money is integer micro-USD.
"""

from collections.abc import Iterable
from datetime import datetime
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import BYTEA, JSONB

from dale.shared.db_naming import NAMING_CONVENTION

METADATA = sa.MetaData(schema="demo", naming_convention=NAMING_CONVENTION)


class PauseReason(StrEnum):
    """Why the control row is paused (`demo.control.reason`); its CHECK is derived from this."""

    INITIAL = "initial"
    OPERATOR = "operator"
    RESET = "reset"
    DEPLOY = "deploy"


class SpendOutcome(StrEnum):
    """How an attempt ended: the stored ones (`demo.spend_request.outcome`: reserved, then settled
    or unknown) and the ones only the ledger's log line carries."""

    RESERVED = "reserved"
    SETTLED = "settled"
    UNKNOWN = "unknown"  # settled with no usage: the reservation stays
    ALREADY_SETTLED = "already_settled"
    SETTLE_FAILED = "settle_failed"
    REFUSED = "refused"
    LEDGER_ERROR = "ledger_error"
    NO_PRICE = "no_price"
    FOREIGN_TICKET = "foreign_ticket"


REASONS = tuple(PauseReason)
RESET_RESULTS = ("ok", "drain_timeout", "reseed_failed")
EVENT_KINDS = ("customer_text", "event", "usage", "error")
HOST_COUNTS = ("live", "in_flight", "transcript_failures", "transcript_full", "reset_failures")
_ADDED = "transcript_full"  # by migration 0007, with its default (log D144)
TOKENS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _at(name: str, nullable: bool = False) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _not_negative(*columns: str) -> list[sa.CheckConstraint]:
    return [sa.CheckConstraint(f"{c} >= 0", name=c) for c in columns]


def _one_of(column: str, values: Iterable[str]) -> sa.CheckConstraint:
    listed = ", ".join(repr(str(v)) for v in values)  # `str` of a StrEnum is its value
    return sa.CheckConstraint(f"{column} IN ({listed})", name=column)


def _single_row() -> list[sa.schema.SchemaItem]:
    return [
        sa.Column("id", sa.SmallInteger, primary_key=True),
        sa.CheckConstraint("id = 1", name="id"),
    ]


control = sa.Table(
    "control",
    METADATA,
    *_single_row(),
    sa.Column("paused", sa.Boolean, nullable=False),
    sa.Column("reason", sa.Text, nullable=False),
    _at("changed_at"),
    _at("reset_requested_at", nullable=True),
    _at("last_reset_at", nullable=True),
    sa.Column("last_reset_result", sa.Text),
    _one_of("reason", REASONS),
    _one_of("last_reset_result", RESET_RESULTS),
)

host_status = sa.Table(
    "host_status",
    METADATA,
    *_single_row(),
    *(
        sa.Column(c, sa.Integer, nullable=False, server_default="0" if c == _ADDED else None)
        for c in HOST_COUNTS
    ),
    _at("started_at"),
    _at("updated_at"),
    *_not_negative(*HOST_COUNTS),
)

spend_day = sa.Table(
    "spend_day",
    METADATA,
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("committed_micros", sa.BigInteger, nullable=False),
    *_not_negative("committed_micros"),
)

spend_request = sa.Table(
    "spend_request",
    METADATA,
    sa.Column("id", sa.Uuid, primary_key=True),
    sa.Column("day", sa.Date, nullable=False),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("reserved_micros", sa.BigInteger, nullable=False),
    sa.Column("cost_micros", sa.BigInteger),  # null until settled
    *(sa.Column(c, sa.Integer) for c in TOKENS),  # null when unknown
    sa.Column("outcome", sa.Text, nullable=False),
    _at("created_at"),
    _at("settled_at", nullable=True),
    sa.CheckConstraint("reserved_micros > 0", name="reserved_micros"),
    *_not_negative("cost_micros", *TOKENS),
    sa.CheckConstraint("(cost_micros IS NULL) = (settled_at IS NULL)", name="settled"),
)

counter = sa.Table(
    "counter",
    METADATA,
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("kind", sa.Text, primary_key=True),
    sa.Column("subject", BYTEA, primary_key=True),  # a keyed hash, never a clear IP (O3)
    sa.Column("count", sa.Integer, nullable=False),
    sa.CheckConstraint("count > 0", name="count"),
)

transcript = sa.Table(
    "transcript",
    METADATA,
    sa.Column("conversation_ref", sa.Uuid, primary_key=True),
    sa.Column("session_hash", BYTEA, nullable=False),  # keyed, never the raw token (O2)
    sa.Column("notice_version", sa.Integer, nullable=False),
    sa.Column("brain_conversation_id", sa.Uuid, nullable=False),
    _at("started_at"),
    sa.CheckConstraint("notice_version > 0", name="notice_version"),
)

transcript_event = sa.Table(
    "transcript_event",
    METADATA,
    sa.Column("conversation_ref", sa.Uuid, primary_key=True),
    sa.Column("seq", sa.Integer, primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("body", JSONB, nullable=False),
    _at("at"),
    sa.ForeignKeyConstraint(
        ["conversation_ref"], ["demo.transcript.conversation_ref"], ondelete="CASCADE"
    ),
    _one_of("kind", EVENT_KINDS),
    *_not_negative("seq"),
)
