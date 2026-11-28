"""What demo mode shares with the page and the composition root (DD42, DD43): the notice, the
visitor, the policy port and the transcript sink.

`NOTICE.version` names the banner and privacy wording the visitor accepts; a wording change bumps
it and regenerates `contracts/v1/notice.json` (the schema generator writes it from this
constant). `NOTICE.retention_days` is the retention that wording states: the host refuses to
start when its setting differs (slice 9e).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, Protocol
from uuid import UUID

from dale.brain.application.model_port import Usage
from dale.channels.web.contract import ResponseEnvelope
from dale.channels.web.errors import WebErrorCode


@dataclass(frozen=True, slots=True)
class Notice:
    version: int
    retention_days: int


NOTICE = Notice(version=1, retention_days=30)
VISITOR_KEY: Final = "visitor"  # the session layer's key in the scope's state (log D72, D76)


@dataclass(frozen=True, slots=True)
class Visitor:
    """Who a demo request is from: the keyed hash of the session cookie, which owns the
    conversation, and the client address, which only the limits read. Neither is stored or
    logged in clear, so both stay out of `repr`. Ownership compares `session_hash` alone, never
    `==` on the visitor: a mobile visitor's address changes while the session stays."""

    session_hash: bytes = field(repr=False)
    client_ip: str = field(repr=False)


class DemoPolicy(Protocol):
    """The demo checks that read state outside the registry (design §4; log D78, D88): step 6
    and the daily counters of step 8, which slices 9e and 10 back with the database.
    `DemoRegistry` calls them with its mutex free. Each answers `None` to let the request on, or
    the code refusing it; a raise is a state that cannot be read, which the registry answers
    with `demo_paused` (fail closed, O3, O5; log D89)."""

    def admit(self) -> WebErrorCode | None:
        """Step 6: the control state readable and not paused, the scheduler alive, and room in
        today's spend for the reference request (DD38). Read before every request and create."""
        ...

    def count_create(self, visitor: Visitor) -> WebErrorCode | None:
        """Step 8 of a create, last before the build: the session and the IP conversations of
        the day, in one transaction, so a refusal consumes neither (DD37)."""
        ...

    def count_turn(self, visitor: Visitor) -> WebErrorCode | None:
        """Step 8 of a turn, last before the backend: the IP turns of the day (DD37). `visitor`
        is the one making the request, not the one that created the conversation (O3 S3.3;
        log D91)."""
        ...


class TranscriptSink(Protocol):
    """Where demo mode saves each conversation (O9, DD40; design §7), called by the routes only,
    after the registry lent the conversation, so a refused request writes nothing (log D102).
    Every argument is a channel value: the session only as its keyed hash, and never the
    request, its address, headers or cookie (S9.2). A call that raises is a failed write: the
    route logs its type, never its text, counts it with `failed` and sends the reply unchanged."""

    def opened(
        self, conversation_id: UUID, brain_id: UUID, session_hash: bytes, notice_version: int
    ) -> None: ...  # the head row, once the create has built the conversation (O7: its version)

    def replied(
        self, ref: UUID, text: str | None, envelope: ResponseEnvelope, usage: Sequence[Usage]
    ) -> None: ...  # the text (`None`: a press), then the reply as sent, in one write after the run

    def failed(self) -> None: ...  # counts one write that raised (`status` shows it, §7)
