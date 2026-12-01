"""Turn latency from the request log (task 17.9a; log D10, D111, D184):

    docker compose logs app | python3 scripts/latency_report.py

reads request log lines on stdin and prints the count, p50 and p95 of `latency_ms` (whole
milliseconds, nearest rank) for `route: message` and `route: confirm`, nothing else, so the output
holds no customer data. The JSON may follow any prefix (the logging format's, Compose's
`app-1  | `); a line that is not a request event with a whole, non-negative `latency_ms` is
skipped, and every status counts."""

import argparse
import json
import math
import sys
from collections.abc import Iterable, Sequence
from typing import Any, TextIO

ROUTES = ("message", "confirm")  # a customer message, and a press of Dale's confirm button
DECODER = json.JSONDecoder()


def latency_of(text: str) -> tuple[str, int] | None:
    """The route and `latency_ms` of a request line, or None for any other line."""
    start = text.find("{")
    if start < 0:
        return None
    try:
        body: Any = DECODER.raw_decode(text[start:])[0]
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("event") != "request":
        return None
    route, ms = body.get("route"), body.get("latency_ms")
    if route not in ROUTES or type(ms) is not int or ms < 0:
        return None
    return route, ms


def percentile(ordered: Sequence[int], q: int) -> int:
    """The nearest-rank percentile of values already sorted, with at least one value."""
    return ordered[math.ceil(q * len(ordered) / 100) - 1]


def report(lines: Iterable[str]) -> str:
    found: dict[str, list[int]] = {route: [] for route in ROUTES}
    for text in lines:
        if (parsed := latency_of(text)) is not None:
            found[parsed[0]].append(parsed[1])
    out = []
    for route, values in found.items():
        ordered = sorted(values)
        p50, p95 = (f"{percentile(ordered, q)} ms" for q in (50, 95)) if ordered else ("n/a", "n/a")
        out.append(f"{route}: count {len(ordered)}, p50 {p50}, p95 {p95}")
    return "\n".join(out) + "\n"


def main(
    argv: Sequence[str] | None = None, stdin: TextIO | None = None, stdout: TextIO | None = None
) -> int:
    description = "Count, p50 and p95 of latency_ms per route, from request log lines on stdin."
    argparse.ArgumentParser(description=description).parse_args(argv)
    (stdout or sys.stdout).write(report(stdin or sys.stdin))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
