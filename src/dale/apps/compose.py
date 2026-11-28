"""The wiring every channel's composition root shares (design D11): one conversation for one
resolved customer, with the brain's turn and confirm and the verifier call. The terminal, the
web host and the eval harness call `compose`; `channel` names the conversation's channel in the
brain's tables, the only thing that differs between them.

`turn_deadline` reads the turn deadline both hosts start with (R9 S9.11, ADR 0011); the eval
harness passes none, so its turns run as recorded. `app_engine` is the engine both hosts use:
every statement of a turn is bounded well under the deadline (DD30, S9.10)."""

from collections.abc import Callable, Mapping, Sequence
from typing import Literal
from uuid import uuid4

import sqlalchemy as sa

from dale.apps import verifier_runner
from dale.apps.env import finite_number
from dale.apps.verifier_runner import VerifierVerdict, request_json, run_verifier
from dale.brain.application.confirm_proposal import ConfirmProposal
from dale.brain.application.model_port import ModelPort
from dale.brain.application.prompt import system_blocks
from dale.brain.application.take_turn import TakeTurn, TurnResult
from dale.brain.application.tools import Tools
from dale.brain.domain.session import SessionContext
from dale.brain.infrastructure.conversation_repository import SqlConversationRepository
from dale.brain.infrastructure.handoff_repository import SqlHandoffRepository
from dale.brain.infrastructure.proposal_repository import SqlProposalRepository
from dale.erp_sim.infrastructure.facade import SqlErpFacade
from dale.erp_sim.public import ErpFacade, SessionCustomer
from dale.shared.clock import Clock
from dale.shared.customer_input import CustomerText, KeyPress
from dale.shared.errors import ErrorCode, Failure, Ok, Result, message_for
from dale.shared.ids import ConversationId, IdGenerator, Uuid4Generator
from dale.shared.shown_events import ShownEvent

type Channel = Literal["terminal", "web"]
type Verifier = Callable[[str], VerifierVerdict]
DEADLINE_VARIABLE, DEFAULT_TURN_SECONDS = "DALE_TURN_DEADLINE_SECONDS", 90.0  # log D10
CONNECT_TIMEOUT = 3  # seconds: a black-holed database fails the health probe fast
# Milliseconds, as PostgreSQL reads them: a statement, a lock wait, an idle open transaction.
# The proposal lock's transaction sits idle while management confirms on another connection
# (`confirm_proposal.py`), so its bound covers several statement rounds (log D31).
SESSION_TIMEOUTS = {
    "statement_timeout": 5_000,
    "lock_timeout": 3_000,
    "idle_in_transaction_session_timeout": 30_000,
}


def app_engine(url: str) -> sa.Engine:
    """The app role's engine for the terminal and the web host. The timeouts travel with the
    connection, not with the role, so the CLI and the reseed keep their own (DD30)."""
    options = " ".join(f"-c {name}={value}" for name, value in SESSION_TIMEOUTS.items())
    return sa.create_engine(
        url, connect_args={"connect_timeout": CONNECT_TIMEOUT, "options": options}
    )


class TurnDeadlineError(ValueError):
    """The configured deadline is not a number above the verifier timeout: the host exits 2."""


def turn_deadline(env: Mapping[str, str]) -> float:
    """Seconds per turn. A deadline at or below the verifier's own timeout could cut a turn
    while its verifier still runs, so it is refused (S9.11); the message names no value."""
    seconds = finite_number(env.get(DEADLINE_VARIABLE) or str(DEFAULT_TURN_SECONDS))
    if seconds is None or not seconds > verifier_runner.TIMEOUT_SECONDS:
        bound = f"{verifier_runner.TIMEOUT_SECONDS:g}"
        raise TurnDeadlineError(f"{DEADLINE_VARIABLE} must be a number of seconds above {bound}")
    return seconds


class ChannelBackend:
    """One conversation: the brain's turn and confirm, and the verifier call (the channel's
    `Backend`). Each turn's result is kept for the harness: its usage and its failure."""

    def __init__(
        self, session: SessionContext, turn: TakeTurn, confirm: ConfirmProposal, verifier: Verifier
    ) -> None:
        self.session, self._turn, self._confirm, self._verifier = session, turn, confirm, verifier
        self.turns: list[TurnResult] = []

    def take_turn(self, said: CustomerText) -> Sequence[ShownEvent]:
        self.turns.append(self._turn(said))
        return self.turns[-1].shown

    def confirm(self, press: KeyPress) -> ShownEvent:
        return self._confirm(press)

    def verify(self, shown: Sequence[ShownEvent]) -> VerifierVerdict:
        s = self.session
        return self._verifier(request_json(s.company_id, s.customer_id, s.conversation_id, shown))


def resolve_customer(
    erp: ErpFacade, company: str, code: str, *, not_found: str
) -> SessionCustomer | tuple[int, str]:
    """The customer through erp_sim's port (D2), or the exit code and message of the refused
    start: 2 and `not_found` when the port names no active customer (it answers an unknown
    company and an unknown customer alike), 1 and the catalog text for any other failure. The
    message holds neither the URL nor any value from the environment."""
    found = erp.find_customer(company, code)
    if not isinstance(found, Failure):
        return found.value
    if found.code is ErrorCode.CUSTOMER_NOT_FOUND:
        return 2, not_found
    return 1, f"{found.code.value}: {message_for(found.code)}"


def compose(
    engine: sa.Engine,
    company: str,
    customer: str,
    model: Callable[[], ModelPort],
    clock: Clock,
    ids: IdGenerator | None = None,
    verifier: Verifier = run_verifier,
    *,
    channel: Channel,
    turn_seconds: float | None = None,
) -> Result[ChannelBackend]:
    """`model` is called only once the customer is resolved, so nothing reaches it first.
    `turn_seconds` is each turn's deadline; `None` (the eval harness) sets none."""
    found = SqlErpFacade(engine, clock).find_customer(company, customer)
    if isinstance(found, Failure):
        return found
    backend = compose_for(
        engine, found.value, model, clock, ids, verifier, channel=channel, turn_seconds=turn_seconds
    )
    return Ok(backend)


def compose_for(
    engine: sa.Engine,
    who: SessionCustomer,
    model: Callable[[], ModelPort],
    clock: Clock,
    ids: IdGenerator | None = None,
    verifier: Verifier = run_verifier,
    *,
    channel: Channel,
    turn_seconds: float | None = None,
) -> ChannelBackend:
    """One conversation for a customer already resolved: the fixed one, or a demo visitor."""
    ids = ids or Uuid4Generator()
    erp: ErpFacade = SqlErpFacade(engine, clock, ids)
    session = SessionContext(who.company_id, who.customer_id, ConversationId(uuid4()))
    proposals, handoffs = SqlProposalRepository(engine), SqlHandoffRepository(engine)
    tools = Tools(session, erp, proposals, ids, handoffs)
    rows = SqlConversationRepository(engine, clock, channel)
    system = system_blocks(who.company_name)
    turn = TakeTurn(session, model(), tools, rows, handoffs, proposals, system, turn_seconds)
    return ChannelBackend(session, turn, ConfirmProposal(session, proposals, erp), verifier)
