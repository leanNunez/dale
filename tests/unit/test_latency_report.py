"""The turn latency reader (task 17.9a; log D10, D111, D184): request log lines on stdin, the
count, p50 and p95 of `latency_ms` for messages and presses, and nothing else on stdout."""

import io
import json
from typing import Any

import pytest

import latency_report as lr


def line(route: str, ms: object, **more: Any) -> str:
    body = {"event": "request", "route": route, "status": 200, "latency_ms": ms} | more
    return json.dumps(body, sort_keys=True)


def run(lines: list[str]) -> str:
    out = io.StringIO()
    assert lr.main([], stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out) == 0
    return out.getvalue()


def test_prints_the_count_p50_and_p95_of_messages_and_presses() -> None:
    lines = [line("message", ms) for ms in (100, 200, 300, 400)]
    lines += [line("confirm", ms) for ms in (1000, 2000)]
    assert run(lines) == (
        "message: count 4, p50 200 ms, p95 400 ms\nconfirm: count 2, p50 1000 ms, p95 2000 ms\n"
    )


@pytest.mark.parametrize(
    ("values", "p50", "p95"),
    [
        ([7], 7, 7),
        ([1, 2], 1, 2),
        (list(range(1, 11)), 5, 10),  # nearest rank: ceil(0.5 * 10) = 5th, ceil(0.95 * 10) = 10th
        (list(range(1, 21)), 10, 19),  # ceil(0.95 * 20) = 19th, not the 20th
        (list(range(1, 101)), 50, 95),
        ([1, 2, 3, 4, 5], 3, 5),  # 2.5 rounds up to the 3rd, not down; 4.75 up to the 5th
        (list(range(1, 12)), 6, 11),  # 10.45 is still the 11th: always up, never to nearest
        ([300, 100, 200], 200, 300),  # sorted first
    ],
)
def test_percentiles_are_the_nearest_rank(values: list[int], p50: int, p95: int) -> None:
    assert lr.percentile(sorted(values), 50) == p50
    assert lr.percentile(sorted(values), 95) == p95
    first = run([line("message", ms) for ms in values]).splitlines()[0]
    assert first == f"message: count {len(values)}, p50 {p50} ms, p95 {p95} ms"


def test_a_route_with_no_line_says_so_without_inventing_a_number() -> None:
    assert run([line("create", 10)]) == (
        "message: count 0, p50 n/a, p95 n/a\nconfirm: count 0, p50 n/a, p95 n/a\n"
    )


def test_a_logging_or_compose_prefix_before_the_json_is_tolerated() -> None:
    body = line("message", 144)
    lines = [
        f"2026-11-30 12:00:00,001 INFO dale.channels.web.request_log: {body}",
        f"app-1  | 2026-11-30 12:00:01,002 INFO dale.channels.web.request_log: {body}",
        f"app-1  | {body}",
        body,
    ]
    assert run(lines).splitlines()[0] == "message: count 4, p50 144 ms, p95 144 ms"


@pytest.mark.parametrize(
    "junk",
    [
        "plain text",
        "INFO uvicorn: started {not json",
        "[1, 2, 3]",
        '"message"',
        json.dumps({"route": "message", "latency_ms": 5}),  # no event: not a request line
        json.dumps({"event": "other", "route": "message", "latency_ms": 5}),
        line("message", None),
        line("message", "5"),
        line("message", True),
        line("message", -1),
        line("message", float("inf")),
        line("message", 12.2),  # the host logs whole milliseconds, so a float is not its line
        '{"event": "request", "route": "message"}',
    ],
)
def test_a_line_that_is_not_a_request_with_a_latency_is_skipped(junk: str) -> None:
    assert run([junk, line("message", 9)]).splitlines()[0] == (
        "message: count 1, p50 9 ms, p95 9 ms"
    )


def test_never_prints_what_the_lines_carry_beyond_the_numbers() -> None:
    secret = "cola de dos y cuarto 11 22 33 44 5"
    lines = [
        line("message", 10, conversation_id="c-7f3a", session="ab12cd34", note=secret),
        f"app-1  | {secret} {line('confirm', 20, code=secret)}",
    ]
    assert run(lines) == (
        "message: count 1, p50 10 ms, p95 10 ms\nconfirm: count 1, p50 20 ms, p95 20 ms\n"
    )


def test_main_reads_the_standard_input_by_default(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(line("message", 4) + "\n"))
    assert lr.main([]) == 0
    assert capsys.readouterr().out.startswith("message: count 1, p50 4 ms, p95 4 ms")
