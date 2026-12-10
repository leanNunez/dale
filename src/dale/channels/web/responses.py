"""The responses every layer of the web host builds (log D111): the one error envelope, its HTTP
form, the empty success envelope and the security headers.

The guard, the session layer, the routes, the request log and the app all answer through these,
so a rejection from any of them has the same shape and the same headers. `secured` wraps a send
so that every response, the application's included, carries the CSP, `nosniff` and `no-referrer`
headers, and API paths also carry `Cache-Control: no-store`; in demo mode every response also
carries HSTS (log D197, D199), which Caddy sent before the host moved behind Render's proxy.
`reject` sends one error envelope straight to the server, closing the connection, for a layer
that stops a request before the application runs.
"""

from collections.abc import Mapping
from typing import Final
from uuid import UUID

from fastapi import Response
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Scope, Send

from dale.channels.web.contract import ErrorBody, ResponseEnvelope
from dale.channels.web.errors import WebErrorCode, message_for, status_for
from dale.channels.web.paths import route_path
from dale.shared.errors import ErrorCode

CSP: Final = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'"
)
SECURITY_HEADERS: Final = {
    "content-security-policy": CSP,
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
}
HSTS: Final = "max-age=31536000"  # no `includeSubDomains`: `onrender.com` is shared (log D197)


def error_envelope(code: WebErrorCode | ErrorCode) -> ResponseEnvelope:
    """The envelope of a response that carries only an error: the code and its catalog text."""
    error = ErrorBody(code=code, message=message_for(code))
    return ResponseEnvelope(
        conversation_id=None, seq=0, events=(), pending_proposal_id=None, error=error
    )


def empty_envelope(conversation_id: UUID | None = None) -> ResponseEnvelope:
    """The envelope with no events and no error: a new conversation's, and the health probe's."""
    return ResponseEnvelope(
        conversation_id=conversation_id, seq=0, events=(), pending_proposal_id=None, error=None
    )


def envelope_response(
    envelope: ResponseEnvelope, status: int, headers: Mapping[str, str] | None = None
) -> Response:
    body = envelope.model_dump_json()
    return Response(body, status_code=status, media_type="application/json", headers=headers)


def error_response(
    code: WebErrorCode | ErrorCode, headers: Mapping[str, str] | None = None
) -> Response:
    return envelope_response(error_envelope(code), status_for(code), headers)


def is_api(path: str) -> bool:
    return path in ("/v1", "/health") or path.startswith(("/v1/", "/health/"))


def secured(scope: Scope, send: Send, *, demo: bool = False) -> Send:
    """`send` with the security headers added to the response start of this request, HSTS too
    in demo mode; the API check reads the routed path (`route_path`), so a root path cannot
    hide an API response."""
    path = route_path(scope)

    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            for name, value in SECURITY_HEADERS.items():
                headers[name] = value
            if is_api(path):
                headers["cache-control"] = "no-store"
            if demo:
                headers["strict-transport-security"] = HSTS
        await send(message)

    return sending


async def reject(code: WebErrorCode, send: Send) -> None:
    body = error_envelope(code).model_dump_json().encode()
    headers = [(b"content-type", b"application/json"), (b"connection", b"close")]
    headers.append((b"content-length", str(len(body)).encode()))
    await send({"type": "http.response.start", "status": status_for(code), "headers": headers})
    await send({"type": "http.response.body", "body": body})
