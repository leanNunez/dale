"""One JSON log line per `/v1` request in demo mode (design §12; O9, O3 S3.6; log D105): the route
kind, status, code, conversation id, 8 hex digits of the session's keyed hash, latency, model
calls, tokens and cost, and never the customer's text, the client's address or its user agent,
not even when a handler raises with the text in its message."""

import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

from dale.brain.application.model_port import Usage
from dale.brain.application.take_turn import TurnResult
from dale.channels.web.app import create_app
from dale.channels.web.conversations import ConversationRegistry, WebConversation
from dale.channels.web.demo import NOTICE, Visitor
from dale.channels.web.guard import AllowList
from dale.channels.web.registry import DemoRegistry
from dale.channels.web.request_log import RequestLog
from dale.channels.web.responses import HSTS
from dale.channels.web.session import session_hash
from tests.unit.channels.web.fakes import (
    ACCEPTED,
    HELLO,
    KEY,
    PEER,
    PID,
    SENT,
    SITE,
    TOKEN,
    FakeBackend,
    Policy,
)

TEXT, AGENT = "zorzal-7c1e quiero yerba", "Mozilla/5.0 (Sonda 7c1e)"
USAGE = (Usage(100, 20, 3, 400), Usage(10, 2, 0, 50))  # two model calls
ZERO = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
ZERO |= {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "cost_micros": 0}


class Ticking:
    """Each reading 0.25 s after the last."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.25
        return self.now


def cost(usage: Sequence[Usage]) -> int:
    return 7 * sum(u.output_tokens for u in usage)


def logged(registry: ConversationRegistry, raising: bool = True) -> TestClient:
    demo = (NOTICE, KEY, None, "privacidad@example.com")
    app = create_app(AllowList.loopback(8000), lambda: True, None, registry, *demo)
    log = RequestLog(app, cost, Ticking())
    return TestClient(log, SITE, client=(PEER, 1), raise_server_exceptions=raising)


def lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    found = [r for r in caplog.records if r.name == "dale.channels.web.request_log"]
    found = [r for r in found if r.levelno == logging.INFO]
    return [json.loads(r.getMessage()) for r in found]


def test_each_v1_request_logs_one_line_with_no_text_address_or_agent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    turn = TurnResult((HELLO,), None, USAGE)
    client = logged(
        DemoRegistry(
            lambda: FakeBackend([turn]),
            Policy(),
            live=10,
            idle_ttl=1800.0,
            lifetime=7200.0,
            concurrent_turns=4,
            conversation_turns=20,
            conversation_presses=20,
        )
    )
    sent = {**SENT, "user-agent": AGENT}
    with caplog.at_level(logging.DEBUG):
        talk = client.post("/v1/conversations", headers=sent, json=ACCEPTED).json()
        path = f"/v1/conversations/{talk['conversation_id']}"
        client.post(f"{path}/messages", headers=sent, json={"text": TEXT})
        client.post(f"/v1/conversations/{UUID(int=9)}/cancel", headers=sent, json={})  # 422
        client.post(
            f"/v1/conversations/{UUID(int=9)}/cancel", headers=sent, json={"proposal_id": str(PID)}
        )
        client.get("/v1/contract", headers={"user-agent": AGENT})
        client.post("/v1/conversations", headers={"origin": "http://evil.example"}, json={})
        client.get("/health")  # not under /v1: no line
    talk_id, hashed = talk["conversation_id"], session_hash(KEY, TOKEN).hex()[:8]

    def line(route: str, status: int, code: str | None, talk: str | None, session: bool) -> Any:
        found = {"event": "request", "route": route, "status": status, "code": code}
        found |= {"conversation_id": talk}
        return found | {"session": hashed if session else None, "latency_ms": 250, **ZERO}

    turned = line("message", 200, None, talk_id, True) | {"calls": 2, "input_tokens": 110}
    turned |= {"output_tokens": 22, "cache_creation_input_tokens": 3}
    assert lines(caplog) == [
        line("create", 201, None, talk_id, True),
        turned | {"cache_read_input_tokens": 450, "cost_micros": 154},
        line("cancel", 422, "invalid_request", None, True),
        line("cancel", 404, "conversation_not_found", None, True),
        line("contract", 200, None, None, False),
        line("create", 403, "forbidden_origin", None, False),
    ]
    for secret in (TEXT, "zorzal", PEER, AGENT, TOKEN):
        assert secret not in caplog.text


class Raising:
    """A registry whose lending raises with the customer's text in its message."""

    def create(self, visitor: Visitor | None = None) -> WebConversation:
        raise AssertionError("not used")

    @contextmanager
    def using(self, conversation_id: UUID, visitor: Visitor | None = None) -> Iterator[Any]:
        raise RuntimeError(TEXT)
        yield


def test_an_unexpected_error_logs_its_type_and_never_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:  # O9: an exception's text may quote the customer's
    client = logged(Raising())  # raises in the test if an exception escaped the layer
    with caplog.at_level(logging.DEBUG):
        path = f"/v1/conversations/{UUID(int=9)}/messages"
        response = client.post(path, headers=SENT, json={"text": TEXT})
    assert (response.status_code, response.json()["error"]["code"]) == (500, "internal_error")
    assert "unexpected RuntimeError on" in caplog.text and "zorzal" not in caplog.text
    assert [line["code"] for line in lines(caplog)] == ["internal_error"]


def test_local_mode_keeps_the_exception_text_and_has_no_request_line(
    caplog: pytest.LogCaptureFixture,
) -> None:  # S11.3 unchanged in local mode
    app: ASGIApp = create_app(AllowList.loopback(8000), lambda: True, None, Raising())
    client = TestClient(app, SITE, client=(PEER, 1), raise_server_exceptions=False)
    with caplog.at_level(logging.DEBUG):
        path = f"/v1/conversations/{UUID(int=9)}/messages"
        client.post(path, headers={**SENT, "cookie": ""}, json={"text": TEXT})
    assert "zorzal" in caplog.text and lines(caplog) == []


def test_a_layer_that_raises_before_the_response_starts_answers_500_and_logs_it(
    caplog: pytest.LogCaptureFixture,
) -> None:  # the guard or the session layer raising, its message quoting the customer

    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError(TEXT)

    client = TestClient(RequestLog(broken, cost), SITE, client=(PEER, 1))
    with caplog.at_level(logging.DEBUG):
        response = client.post("/v1/conversations", headers=SENT, json=ACCEPTED)
    [line] = lines(caplog)
    assert (response.status_code, line["status"], line["code"]) == (500, 500, "internal_error")
    assert response.json()["error"]["code"] == "internal_error"
    assert response.headers["x-content-type-options"] == "nosniff"  # the guard's headers
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["strict-transport-security"] == HSTS  # a demo layer (log D199)
    assert "RuntimeError" in caplog.text and "zorzal" not in caplog.text
