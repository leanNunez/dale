"""One JSON log line per `/v1` request in demo mode (design §12; O9, O3 S3.6; log D105).

`RequestLog` wraps the guarded app, outermost, so a request the guard or the session layer
refuses has its line too. It reads the status from the response start, and the code and the
conversation id from the envelope it sends (every other field of the body is dropped). Through
`note`, the session layer adds the visitor's keyed hash, of which only the first 8 hex digits
are logged, and the routes add the usage of the reply's model calls, which `cost` prices. No
text, address, user agent or other header is read. An exception that escapes the app (the
server error handler re-raises it once it has answered) ends here, logged by its type only,
so the server never logs its text, which may quote the customer's. One that escapes before the
response started is answered here with the standard 500 `internal_error` (`responses.py`). Local
mode has no layer.
"""

import json
import logging
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, fields
from typing import Any, Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from dale.brain.application.model_port import Usage
from dale.channels.web.demo import Visitor
from dale.channels.web.errors import WebErrorCode
from dale.channels.web.paths import route_path
from dale.channels.web.responses import reject, secured
from dale.shared.failure_log import fail_closed

ACTIONS: Final = {"messages": "message", "confirm": "confirm", "cancel": "cancel"}
TOKENS: Final = tuple(f.name for f in fields(Usage))
log = logging.getLogger(__name__)


@dataclass(slots=True)
class _Notes:
    session: bytes | None = None
    usage: tuple[Usage, ...] = ()


# The notes of the request `RequestLog` is answering: a sync route runs on a worker thread in a
# copy of this context, so it holds the same object.
_NOTES: ContextVar[_Notes | None] = ContextVar("dale_request_notes", default=None)


def note(visitor: Visitor | None = None, usage: Sequence[Usage] = ()) -> None:
    """What only the session layer and the routes know; nothing outside `RequestLog`."""
    found = _NOTES.get()
    if found is not None and visitor is not None:
        found.session = visitor.session_hash
    if found is not None and usage:
        found.usage = tuple(usage)


def route_kind(path: str) -> str:
    parts = path.split("/")[1:]
    if parts in (["v1", "conversations"], ["v1", "contract"]):
        return "create" if parts[1] == "conversations" else "contract"
    if len(parts) == 4 and parts[:2] == ["v1", "conversations"]:
        return ACTIONS.get(parts[3], "other")
    return "other"


class RequestLog:
    def __init__(
        self,
        app: ASGIApp,
        cost: Callable[[Sequence[Usage]], int],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app, self._cost, self._monotonic = app, cost, monotonic

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = route_path(scope) if scope["type"] == "http" else ""
        if not (path == "/v1" or path.startswith("/v1/")):
            await self.app(scope, receive, send)
            return
        notes, started, status, body = _Notes(), self._monotonic(), [0], list[bytes]()

        async def sending(message: Message) -> None:
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            elif message["type"] == "http.response.body":
                body.append(message.get("body", b""))
            await send(message)

        token = _NOTES.set(notes)
        try:
            await self.app(scope, receive, sending)
        except Exception as error:  # answered already by the server error handler, or not yet
            # class only: the error's text may be the customer's
            fail_closed(log, "request ended", error, class_only=True)
            if not status[0]:
                with suppress(Exception):  # the client may have gone
                    await reject(WebErrorCode.INTERNAL_ERROR, secured(scope, sending, demo=True))
        finally:
            _NOTES.reset(token)
        elapsed = round((self._monotonic() - started) * 1000)
        line = self._line(path, status[0], _envelope(b"".join(body)), notes)
        log.info(json.dumps(line | {"latency_ms": elapsed}, sort_keys=True))

    def _line(self, path: str, status: int, envelope: dict[str, Any], notes: _Notes) -> Any:
        error = envelope.get("error")
        line = {"event": "request", "route": route_kind(path), "status": status}
        line |= {"code": error.get("code") if isinstance(error, dict) else None}
        line |= {"conversation_id": envelope.get("conversation_id")}
        line |= {"session": notes.session.hex()[:8] if notes.session else None}
        line |= {name: sum(getattr(u, name) for u in notes.usage) for name in TOKENS}
        return line | {"calls": len(notes.usage), "cost_micros": self._cost(notes.usage)}


def _envelope(body: bytes) -> dict[str, Any]:
    try:
        found = json.loads(body)
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}
