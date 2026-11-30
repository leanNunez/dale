"""The local model stub of slice L (L.2): the Messages API on loopback only, answering the
adapter's own requests with the replies of one committed recording, `usage` included (log D111).
The adapter is the real `AnthropicModel`, over the SDK pointed at the stub."""

import io
import json
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import redirect_stderr
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import anthropic
import pytest

import local_model_stub as stub
from dale.brain.application.model_port import ModelRequest, ModelResponse, Usage
from dale.brain.infrastructure.anthropic_model import AnthropicModel

ASK: dict[str, Any] = {"role": "user", "content": "Buenas, necesito 20 colas de dos y cuarto"}
SEARCH: dict[str, Any] = {
    "role": "assistant",
    "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}],
}
RESULT: dict[str, Any] = {
    "role": "user",
    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "[]"}],
}


@pytest.fixture
def server() -> Iterator[stub.Stub]:
    running = stub.serve(0, stub.load_replies(stub.DEFAULT_RECORDING))
    thread = threading.Thread(
        target=running.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    yield running
    running.shutdown()
    running.server_close()
    thread.join()


def model(server: stub.Stub) -> AnthropicModel:
    url = f"http://127.0.0.1:{server.server_address[1]}"
    # The SDK needs some authorization header; the stub never reads it.
    client = anthropic.Anthropic(base_url=url, default_headers={"Authorization": "Bearer stub"})
    return AnthropicModel(client)


def ask(model: AnthropicModel, *messages: dict[str, Any]) -> ModelResponse:
    return model.complete(ModelRequest(system=(), tools=(), messages=messages))


def test_the_adapter_reads_the_recorded_turn_step_by_step(server: stub.Stub) -> None:
    found = model(server)
    first = ask(found, ASK)
    assert [call.name for call in first.tool_calls] == ["search_products"]
    assert first.usage == Usage(109, 56, 0, 1569)  # the recording's usage, parsed by the adapter
    second = ask(found, ASK, SEARCH, RESULT)
    assert [call.name for call in second.tool_calls] == ["prepare_order"]
    last = ask(found, ASK, SEARCH, RESULT, SEARCH, RESULT)
    assert not last.tool_calls and "Armé la propuesta" in last.text


def last_assistant() -> dict[str, Any]:
    return {"role": "assistant", "content": [{"type": "text", "text": "listo"}]}


def test_a_new_customer_message_starts_the_recording_again(
    server: stub.Stub,
) -> None:
    again = ask(model(server), ASK, last_assistant(), {"role": "user", "content": "otra"})
    assert [call.name for call in again.tool_calls] == ["search_products"]


def test_a_step_past_the_recording_repeats_its_last_reply(server: stub.Stub) -> None:
    steps = [SEARCH, RESULT] * 6
    assert not ask(model(server), ASK, *steps).tool_calls


def test_the_stub_listens_on_loopback_only(server: stub.Stub) -> None:
    assert stub.HOST == "127.0.0.1" and server.server_address[0] == "127.0.0.1"


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("POST", "/v1/other", b"{}", 404),
        ("GET", "/v1/messages", None, 405),
        ("POST", "/v1/messages", b"not json", 400),
        ("POST", "/v1/messages", b'{"messages": []}', 400),
        ("POST", "/v1/messages", b"[1]", 400),
    ],
)
def test_anything_else_gets_a_json_error(
    server: stub.Stub, method: str, path: str, body: bytes | None, status: int
) -> None:
    conn = HTTPConnection("127.0.0.1", server.server_address[1])
    conn.request(method, path, body=body)
    reply = conn.getresponse()
    assert reply.status == status and "error" in json.loads(reply.read())


def test_the_stub_logs_the_method_and_path_never_the_body(
    server: stub.Stub,
) -> None:
    secret = "texto del cliente"
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_address[1]}/v1/messages",
        data=json.dumps({"messages": [{"role": "user", "content": secret}]}).encode(),
        headers={"User-Agent": "probe/9", "Authorization": "Bearer token-9"},
    )
    out = io.StringIO()
    with redirect_stderr(out), urllib.request.urlopen(request) as reply:
        assert reply.status == 200
    assert "POST /v1/messages 200" in out.getvalue()
    assert not any(word in out.getvalue() for word in (secret, "probe/9", "token-9", "127.0.0.1:"))


def test_a_recording_with_no_reply_is_refused(tmp_path: Path) -> None:
    empty = tmp_path / "run.jsonl"
    empty.write_text("")
    with pytest.raises(SystemExit):
        stub.load_replies(empty)
