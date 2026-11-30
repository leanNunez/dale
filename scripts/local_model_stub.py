"""A local stand-in for the Anthropic Messages API (slice L, task L.2): `python3
scripts/local_model_stub.py --port 9099`. It listens on 127.0.0.1 only (there is no option for
another address) and answers `POST /v1/messages` with the replies of one committed recording,
`usage` included, so the host can run a whole turn with no key and no live model.

The n-th request of a turn gets the n-th recorded reply: a turn starts at the last message that
is not a tool result, and the step is the number of assistant messages after it. A step past the
recording repeats its last reply. The request is read only to find the step. It logs the method,
path and status of each request on stderr, never a body, a header or an address."""

import argparse
import json
import sys
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"
DEFAULT_RECORDING = (
    Path(__file__).resolve().parents[1]
    / "evals/recordings/claude-haiku-5-5/order-cola-ok/run-1.jsonl"
)
MAX_BODY = 4_000_000

Json = dict[str, Any]


def load_replies(path: Path) -> list[Json]:
    """The recorded replies of one run, in step order."""
    lines = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if not lines:
        raise SystemExit(f"no reply in {path.name}")
    return [line["message"] for line in sorted(lines, key=lambda line: line["step"])]


def step_of(messages: Sequence[Json]) -> int:
    """How many assistant messages the current turn already holds."""
    step = 0
    for message in reversed(messages):
        content = message.get("content")
        if message.get("role") == "assistant":
            step += 1
        elif not (
            isinstance(content, list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        ):
            break
    return step


class Stub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, replies: list[Json]) -> None:
        super().__init__((HOST, port), Handler)
        self.replies = replies


class Handler(BaseHTTPRequestHandler):
    server: Stub

    def do_POST(self) -> None:
        if self.path != "/v1/messages":
            return self.reply(404, {"error": "not found"})
        try:
            size = int(self.headers.get("Content-Length", ""))
            body = json.loads(self.rfile.read(size)) if 0 <= size <= MAX_BODY else None
            messages = body["messages"] if isinstance(body, dict) else None
        except (ValueError, KeyError):
            messages = None
        if not isinstance(messages, list) or not messages:
            return self.reply(400, {"error": "a messages list is required"})
        replies = self.server.replies
        self.reply(200, replies[min(step_of(messages), len(replies) - 1)])

    def do_GET(self) -> None:
        self.reply(405, {"error": "method not allowed"})

    def reply(self, status: int, body: Json) -> None:
        data = json.dumps(body).encode()
        print(f"{self.command} {self.path} {status}", file=sys.stderr, flush=True)
        self.send_response(status, None)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        """The default log line names the client's address and headers: say nothing."""


def serve(port: int, replies: list[Json]) -> Stub:
    return Stub(port, replies)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"A local model stub on {HOST}.")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--recording", type=Path, default=DEFAULT_RECORDING)
    args = parser.parse_args(argv)
    server = serve(args.port, load_replies(args.recording))
    print(f"model stub listening on {HOST}:{args.port}", file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
