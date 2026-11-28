"""The conversation routes of the web host (W2, W4, W6, W14, D14; design §3, §4.2).

Each answers with one `ResponseEnvelope` and its status: 200 (201 for a new conversation), or the
status of the error code it carries. A command is validated by its contract model before the
handler runs, so a body with a missing, wrong or unknown field (a client total, a customer or
company id) executes nothing. The customer is the one the host was started for: no route takes
it from the page. `SendMessage` becomes only `CustomerText`, so typed text, "dale" included,
reaches the model and never a confirm (S6.2); only `/confirm` presses. Every route hands the
registry the visitor the session layer put in the request's state, `None` in local mode. In demo
mode the create route also parses `StartConversation` (step 4 of design §4), the one place a
route reads the mode; every other demo step comes from the registry (log D78). Demo mode's
transcript sink gets the head row once a create has built its conversation, and the customer text
and the reply of each request the registry lent, inside `using` (O9; log D102).
"""

import logging
from collections.abc import Callable, Mapping
from contextlib import suppress
from uuid import UUID

from fastapi import FastAPI, Request, Response
from pydantic_core import PydanticSerializationError

from dale.brain.application.model_port import Usage
from dale.channels.web.contract import (
    CancelProposal,
    PressDale,
    ResponseEnvelope,
    SendMessage,
    StartConversation,
)
from dale.channels.web.conversations import (
    BackendUnavailableError,
    ConversationRegistry,
    Reply,
    WebConversation,
)
from dale.channels.web.demo import VISITOR_KEY, Notice, TranscriptSink, Visitor
from dale.channels.web.errors import WebErrorCode, status_for
from dale.channels.web.guard import error_envelope
from dale.channels.web.request_log import note
from dale.shared.customer_input import CustomerText
from dale.shared.errors import ErrorCode

CONVERSATION = "/v1/conversations/{conversation_id}"
REFUSED = (WebErrorCode.RATE_LIMITED, WebErrorCode.DEMO_BUSY, WebErrorCode.CONVERSATION_BUSY)
log = logging.getLogger(__name__)


def envelope_response(
    envelope: ResponseEnvelope, status: int, headers: Mapping[str, str] | None = None
) -> Response:
    body = envelope.model_dump_json()
    return Response(body, status_code=status, media_type="application/json", headers=headers)


def error_response(
    code: WebErrorCode | ErrorCode, headers: Mapping[str, str] | None = None
) -> Response:
    return envelope_response(error_envelope(code), status_for(code), headers)


def add_routes(
    api: FastAPI,
    registry: ConversationRegistry,
    demo: Notice | None = None,
    sink: TranscriptSink | None = None,
) -> None:
    """Sync handlers: FastAPI runs them on its threadpool, since the brain, the database and the
    verifier all block (D12). `demo` is read here only, for the create route (log D78); `sink`
    is demo mode's transcript sink, `None` writes nothing."""

    def create(request: Request) -> Response:
        """A new conversation for the fixed customer; local mode ignores any body (S14.2)."""
        visitor = _visitor(request)
        try:
            talk = registry.create(visitor)
        except BackendUnavailableError as error:
            return error_response(error.code)
        if not isinstance(talk, WebConversation):
            return error_response(talk)
        if demo is not None and visitor is not None:  # the version the create was checked for
            made, hashed, version = talk, visitor.session_hash, demo.version
            _write(sink, lambda s: s.opened(made.id, made.brain_conversation_id, hashed, version))
        new = ResponseEnvelope(
            conversation_id=talk.id, seq=0, events=(), pending_proposal_id=None, error=None
        )
        return envelope_response(new, 201)

    if demo is None:
        api.post("/v1/conversations")(create)
    else:
        accepted = demo.version

        @api.post("/v1/conversations")
        def create_demo(command: StartConversation, request: Request) -> Response:
            """Step 4 of design §4: an absent or other notice version is `notice_not_accepted`
            before the registry runs a step, so `{}` answers it even while paused (S7.2, S7.3);
            an unknown or loose field is `invalid_request` (S14.2, log D63)."""
            if command.notice_version != accepted:
                return error_response(WebErrorCode.NOTICE_NOT_ACCEPTED)
            return create(request)

    @api.post(f"{CONVERSATION}/messages")
    def message(conversation_id: UUID, command: SendMessage, request: Request) -> Response:
        said = CustomerText(command.text)
        return _answer(
            registry, conversation_id, request, lambda t: t.turn(said), sink, command.text
        )

    @api.post(f"{CONVERSATION}/confirm")
    def confirm(conversation_id: UUID, command: PressDale, request: Request) -> Response:
        """The Dale button, and the only route that can reach `ConfirmProposal` (S2.1): the press
        carries only the id, the gate confirms only the pending one, and the order is built from
        the stored proposal (S7.4)."""
        proposal = command.proposal_id
        return _answer(registry, conversation_id, request, lambda t: t.press(proposal), sink)

    @api.post(f"{CONVERSATION}/cancel")
    def cancel(conversation_id: UUID, command: CancelProposal, request: Request) -> Response:
        """Clears the pending proposal only; the database is not touched (S7.6)."""
        proposal = command.proposal_id
        return _answer(registry, conversation_id, request, lambda t: t.cancel(proposal), sink)


def _visitor(request: Request) -> Visitor | None:
    """The session layer's visitor; local mode has no layer, so none. A registry that needs one
    refuses `None` (DemoRegistry, log D77)."""
    found = getattr(request.state, VISITOR_KEY, None)
    return found if isinstance(found, Visitor) else None


def _answer(
    registry: ConversationRegistry,
    conversation_id: UUID,
    request: Request,
    run: Callable[[WebConversation], Reply],
    sink: TranscriptSink | None = None,
    said: str | None = None,
) -> Response:
    """The registry's code answers an id it refuses: one this host does not hold, one from before
    a restart included, is not found (S17.2). The request runs and is serialized inside `using`,
    before it is sent: a reply that cannot be withdraws its pending proposal, which the customer
    never saw, and answers `internal_error` (B66). The sink writes then, never a refusal (D102)."""
    with registry.using(conversation_id, _visitor(request)) as talk:
        if not isinstance(talk, WebConversation):
            return error_response(talk)
        saved, used = error_envelope(WebErrorCode.INTERNAL_ERROR), tuple[Usage, ...]()  # if unsent
        try:
            reply = run(talk)
            used = reply.usage
            note(usage=used)  # for the request's log line (design §12)
            body = reply.envelope.model_dump_json()
            saved = reply.envelope
        except PydanticSerializationError as error:  # its text is the customer's: never logged
            talk.withdraw(reply.envelope.pending_proposal_id)
            log.error("reply of conversation %s not sent: %s", talk.id, type(error).__name__)
            return error_response(WebErrorCode.INTERNAL_ERROR)
        finally:  # the text with the reply, one write; an exception leaves the text and the code
            if not saved.error or saved.error.code not in REFUSED:  # refused: no row (D102)
                _write(sink, lambda s: s.replied(talk.id, said, saved, used))
    return Response(body, status_code=reply.status, media_type="application/json")


def _write(sink: TranscriptSink | None, write: Callable[[TranscriptSink], None]) -> None:
    """A write that raises is logged by type only (a driver error quotes its parameters, the
    customer's text), counted, and changes nothing else: the reply goes as built (O9, DD40)."""
    if sink is None:
        return
    try:
        write(sink)
    except Exception as error:
        log.error("transcript write failed: %s", type(error).__name__)
        with suppress(Exception):
            sink.failed()
