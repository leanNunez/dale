"""Demo settings (O1, log D9, D23): read only in demo mode, from `DALE_DEMO_*` variables. A
missing or invalid value stops the host (exit 2); a message names the variable, never a value.
The secret stays out of `repr`. `DALE_DEMO_CLIENT_IP_HEADER` names the one header that holds the
client IP behind Render (log D204), lowercase; unset, the DD36 rule holds, and an empty value is
refused like any other name (log D214)."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal, DecimalException

from dale.apps import verifier_runner
from dale.apps.compose import SESSION_TIMEOUTS
from dale.apps.env import finite_number, text, whole_number

P = "DALE_DEMO_"
SECRET, TEMPLATE, CONTACT = f"{P}SESSION_SECRET", f"{P}TEMPLATE_CUSTOMER", f"{P}PRIVACY_CONTACT"
CAP, RESET_AT, DRAIN = f"{P}DAILY_CAP_USD", f"{P}RESET_AT", f"{P}DRAIN_SECONDS"
IP_HEADER, IP_HEADERS = f"{P}CLIENT_IP_HEADER", ("CF-Connecting-IP", "True-Client-IP")  # D204
MAX_COUNT, MAX_RETENTION, MAX_CAP = 10_000, 365, Decimal("5.00")  # log D35
COUNTS = {  # field: (variable, default, maximum), each a whole number from 1
    "concurrent_turns": (f"{P}CONCURRENT_TURNS", 4, MAX_COUNT),
    "live_conversations": (f"{P}LIVE_CONVERSATIONS", 10, MAX_COUNT),
    "session_conversations_per_day": (f"{P}SESSION_CONVERSATIONS_PER_DAY", 3, MAX_COUNT),
    "conversation_turns": (f"{P}CONVERSATION_TURNS", 20, MAX_COUNT),
    "conversation_presses": (f"{P}CONVERSATION_PRESSES", 20, MAX_COUNT),  # log D111
    "ip_turns_per_day": (f"{P}IP_TURNS_PER_DAY", 60, MAX_COUNT),
    "ip_conversations_per_day": (f"{P}IP_CONVERSATIONS_PER_DAY", 4, MAX_COUNT),  # log D111
    "idle_ttl_minutes": (f"{P}IDLE_TTL_MINUTES", 30, MAX_COUNT),
    "conversation_lifetime_minutes": (f"{P}CONVERSATION_LIFETIME_MINUTES", 120, MAX_COUNT),  # D123
    "retention_days": (f"{P}RETENTION_DAYS", 30, MAX_RETENTION),
    "transcript_events": (f"{P}TRANSCRIPT_EVENTS", 500, MAX_COUNT),  # per conversation (log D111)
}
DEFAULT_CAP, DEFAULT_RESET_AT, DEFAULT_DRAIN = "0.50", "04:00", "240"  # log D6, D11, D23
MIN_SECRET = 32  # characters
STATEMENT_ROUND = SESSION_TIMEOUTS["statement_timeout"] / 1000  # seconds
DRAIN_MARGIN = 30.0
CONTACT_SHAPE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")


class DemoSettingsError(ValueError):
    """A demo setting is missing or invalid: the host refuses to start (O1)."""


@dataclass(frozen=True)
class DemoSettings:
    session_secret: bytes = field(repr=False)
    template_customer: str
    privacy_contact: str
    daily_cap_micros: int
    reset_at: time
    drain_seconds: float
    concurrent_turns: int
    live_conversations: int
    session_conversations_per_day: int
    conversation_turns: int
    conversation_presses: int
    ip_turns_per_day: int
    ip_conversations_per_day: int
    idle_ttl_minutes: int
    conversation_lifetime_minutes: int
    retention_days: int
    transcript_events: int
    client_ip_header: str | None = None


def drain_floor(turn_seconds: float, press_wait: float) -> float:
    """The slowest honest turn (deadline, one statement round, verifier) or press (its wait,
    verifier), plus a margin; the drain bound must be above it (log D23, S11.7)."""
    verifier = verifier_runner.TIMEOUT_SECONDS
    return max(turn_seconds + STATEMENT_ROUND + verifier, press_wait + verifier) + DRAIN_MARGIN


def parse(env: Mapping[str, str], *, turn_seconds: float, press_wait: float) -> DemoSettings:
    secret, template, contact = (env.get(name, "").strip() for name in (SECRET, TEMPLATE, CONTACT))
    if len(secret) < MIN_SECRET:
        raise DemoSettingsError(f"{SECRET} must be set to at least {MIN_SECRET} characters")
    if not template:
        raise DemoSettingsError(f"{TEMPLATE} must be set")
    if not CONTACT_SHAPE.fullmatch(contact):
        raise DemoSettingsError(f"{CONTACT} must be set to an email address")
    counts = {name: _count(env, *spec) for name, spec in COUNTS.items()}
    drain = _number(env, DRAIN, DEFAULT_DRAIN)
    if not drain > drain_floor(turn_seconds, press_wait):  # the message names no deadline
        v = verifier_runner.TIMEOUT_SECONDS
        formula = f"max(turn deadline + {STATEMENT_ROUND + v:g} s, {press_wait + v:g} s)"
        formula += f" + {DRAIN_MARGIN:g} s"
        raise DemoSettingsError(f"{DRAIN} must be above {formula}")
    return DemoSettings(
        secret.encode(),
        template,
        contact,
        daily_cap(env),
        _reset_at(env),
        drain,
        **counts,
        client_ip_header=_ip_header(env),
    )


def _ip_header(env: Mapping[str, str]) -> str | None:
    if (raw := env.get(IP_HEADER)) is None:
        return None
    if raw.lower() not in (name.lower() for name in IP_HEADERS):
        raise DemoSettingsError(f"{IP_HEADER} must be {' or '.join(IP_HEADERS)}")
    return raw.lower()


def _count(env: Mapping[str, str], variable: str, default: int, maximum: int) -> int:
    if (count := whole_number(env, variable, default, maximum)) is None:
        raise DemoSettingsError(f"{variable} must be a whole number from 1 to {maximum}")
    return count


def _number(env: Mapping[str, str], variable: str, default: str) -> float:
    if (value := finite_number(text(env, variable, default))) is None:
        raise DemoSettingsError(f"{variable} must be a number of seconds")
    return value


def daily_cap(env: Mapping[str, str]) -> int:
    """US dollars to whole micro-USD: above 0, at most the bound, no finer than a micro-dollar."""
    try:
        dollars = Decimal(text(env, CAP, DEFAULT_CAP) or "NaN")
        if dollars.is_finite() and 0 < dollars <= MAX_CAP and (micros := dollars * 10**6) % 1 == 0:
            return int(micros)
    except DecimalException:  # an overflow or a signalling NaN too, never a traceback
        pass
    raise DemoSettingsError(f"{CAP} must be an amount of US dollars above 0 and at most {MAX_CAP}")


def retention_days(env: Mapping[str, str]) -> int:
    """The retention the purge applies: the one setting, held to the notice's period as the host
    holds it (log D140, D148), so the command and the notice never name two periods. The notice
    is the web channel's (contract 13), so the default stands for it, and a unit test pins the
    two equal."""
    variable, notice, _ = COUNTS["retention_days"]
    if (days := _count(env, *COUNTS["retention_days"])) != notice:
        raise DemoSettingsError(f"{variable} must be {notice}, the notice's retention")
    return days


def _reset_at(env: Mapping[str, str]) -> time:
    raw = env.get(RESET_AT) or DEFAULT_RESET_AT
    if not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", raw):
        raise DemoSettingsError(f"{RESET_AT} must be a time as HH:MM")
    return time.fromisoformat(raw)
