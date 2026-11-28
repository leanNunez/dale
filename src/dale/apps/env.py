"""The environment parsers the hosts share (log D111): a missing or invalid value is `None`, and
the caller raises its own error naming the variable, never the value.

A value is read only if it is ASCII (no other script's digits) and short, so a conversion never
sees a long or exotic string; `finite_number` is for the one setting that has no such bound
(the turn deadline).
"""

import math
from collections.abc import Mapping

MAX_RAW = 20  # characters: a longer value is refused before any conversion


def text(
    env: Mapping[str, str], variable: str, default: str, *, max_chars: int = MAX_RAW
) -> str | None:
    """The value (or the default when unset or empty) if it is short and ASCII, else None."""
    raw = env.get(variable) or default
    return raw if raw.isascii() and len(raw) <= max_chars else None


def whole_number(
    env: Mapping[str, str], variable: str, default: int, maximum: int, *, max_chars: int = MAX_RAW
) -> int | None:
    """A whole number from 1 to `maximum`, or None."""
    raw = text(env, variable, str(default), max_chars=max_chars)
    return int(raw) if raw and raw.isdigit() and 0 < int(raw) <= maximum else None


def finite_number(raw: str | None) -> float | None:
    """`raw` as a finite number, or None (not a number, infinite, or no value)."""
    try:
        value = float(raw or "nan")
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def names(env: Mapping[str, str], variable: str) -> list[str]:
    """The non-blank entries of a comma-separated list."""
    return [name for name in env.get(variable, "").split(",") if name.strip()]
