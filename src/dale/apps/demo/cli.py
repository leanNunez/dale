"""The operator CLI (O6, design §7), run on the server as the app role:

    python -m dale.apps.demo pause [--reason operator|deploy]
    python -m dale.apps.demo resume [--if-reason operator|deploy]
    python -m dale.apps.demo status
    python -m dale.apps.demo reset
    python -m dale.apps.demo purge --expired | --conversation <reference>

It connects through `DALE_APP_DATABASE_URL` (`dale_app`, which may only read and update the
control row, delete transcripts and counters, and read the other demo tables) and loads no web
stack (import contract 13).
Exit 0 when the state is as asked or every status field was read and none alerts, 1 when the
control row cannot be read or written (S6.2) or a status field is unknown, 2 on bad arguments, a
missing or unusable URL or retention setting, or a malformed reference, 3 when
`resume --if-reason` left a pause with another reason in place, 5 when `resume --if-reason
deploy` handed its pause to a pending reset (log D172: the deploy succeeded; the reset lifts the
pause on `ok`), 4 when `status` read every field
and the demo is paused or the host is not reporting (S6.4), so an alert can watch the exit code
alone; 1 takes precedence over 4. `reset` only asks the host for the nightly reset (it sets
`reset_requested_at`, which the host's scheduler polls, DD32): 0 when written, 1 when not.
`purge` exits 0 when it deleted what was asked, also when
nothing matched (it is idempotent, log D141), and 1 when the store fails. Output holds states,
reasons, numbers and error classes only, never the URL, a reference or any other value from the
environment, and never customer text."""

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from uuid import UUID

import sqlalchemy as sa

from dale.apps.compose import app_engine
from dale.apps.demo.control import ControlError, Outcome, SqlControl
from dale.apps.demo.settings import DemoSettingsError, daily_cap, retention_days
from dale.apps.demo.status import alerting, describe, report
from dale.apps.demo.transcripts import purge_conversation, purge_expired
from dale.shared.clock import Clock, SystemClock

URL_VARIABLE = "DALE_APP_DATABASE_URL"
KEPT = 3  # exit status: `resume --if-reason` found a pause with another reason and kept it
ALERT = 4  # exit status: `status` read a paused demo or a host not reporting (log D111)
PENDING = 5  # exit status: `resume --if-reason deploy` handed the pause to a pending reset (D172)
CLI_REASONS = ("operator", "deploy")  # the reset pauses from inside the host, never from here


def reference(raw: str) -> UUID:
    """A conversation reference as the page shows it: a UUID in its canonical form, in either
    case. The message never holds the value."""
    try:
        parsed = UUID(raw)
    except ValueError:
        parsed = None
    if parsed is None or str(parsed) != raw.lower():
        raise argparse.ArgumentTypeError("not a conversation reference (a UUID, as the page shows)")
    return parsed


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dale.apps.demo")
    commands = parser.add_subparsers(dest="command", required=True)
    pause = commands.add_parser("pause", help="pause the demo (idempotent)")
    pause.add_argument("--reason", choices=CLI_REASONS, default="operator")
    resume = commands.add_parser("resume", help="resume the demo (idempotent)")
    resume.add_argument(
        "--if-reason", choices=CLI_REASONS, help="resume only a pause with this reason"
    )
    commands.add_parser("status", help="print the operator's view of the demo")
    commands.add_parser("reset", help="ask the host to run the nightly reset at its next tick")
    purge = commands.add_parser(
        "purge", help="delete transcripts (O9)"
    ).add_mutually_exclusive_group(required=True)
    purge.add_argument("--expired", action="store_true", help="older than the retention")
    purge.add_argument("--conversation", type=reference, metavar="REFERENCE")
    return parser


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    engine_for: Callable[[str], sa.Engine] = app_engine,
    clock: Clock | None = None,
) -> int:
    try:
        args = parser().parse_args(argv)
    except SystemExit as stop:  # argparse printed the usage: 2 on bad arguments
        return stop.code if isinstance(stop.code, int) else 2
    env = os.environ if env is None else env
    url = env.get(URL_VARIABLE)
    if not url:
        print(f"{URL_VARIABLE} must be set", file=sys.stderr)
        return 2
    try:
        engine = engine_for(url)
    except Exception as error:  # a malformed URL's message holds parts of it: the class only
        print(
            f"{URL_VARIABLE} is not a usable database URL ({type(error).__name__})", file=sys.stderr
        )
        return 2
    clock = clock or SystemClock()
    try:
        if args.command == "status":
            return _status(engine, clock, env)
        if args.command == "purge":
            return _purge(engine, clock, env, args)
        control = SqlControl(engine, clock)
        try:
            done = _run(control, args)
        except ControlError as error:
            print(f"{args.command} failed: {error}", file=sys.stderr)
            return 1
        kept = args.command == "resume" and done.state.paused  # a pause with another reason
        handed = kept and done.changed  # a deploy resume handed its pause to a pending reset
        said = "done" if done.changed else "not resumed" if kept else "no change"
        said = "requested" if args.command == "reset" else said
        said = "not resumed, reset pending" if handed else said
        print(f"{args.command}: {said}; {describe(done.state)}")
        return PENDING if handed else KEPT if kept else 0
    finally:
        engine.dispose()


def _status(engine: sa.Engine, clock: Clock, env: Mapping[str, str]) -> int:
    try:
        cap: int | None = daily_cap(env)
    except DemoSettingsError:
        cap = None
    fields = report(engine, clock, cap)
    for name, value in fields:
        unread = "unknown, so the host treats it as paused" if name == "control" else "unknown"
        print(f"{name}: {unread if value is None else value}")
    if any(value is None for _, value in fields):
        return 1
    return ALERT if alerting(fields) else 0


def _purge(
    engine: sa.Engine, clock: Clock, env: Mapping[str, str], args: argparse.Namespace
) -> int:
    try:
        days = retention_days(env) if args.expired else 0
    except DemoSettingsError as error:
        print(f"purge: {error}", file=sys.stderr)
        return 2
    try:
        if args.expired:
            gone = purge_expired(engine, clock, days)
        else:
            gone = purge_conversation(engine, args.conversation)
    except sa.exc.SQLAlchemyError as error:
        print(f"purge failed: {type(error).__name__}", file=sys.stderr)
        return 1
    counters = f", {gone.counters} counters" if args.expired else ""
    print(f"purge: {gone.transcripts} transcripts, {gone.events} events{counters} deleted")
    return 0


def _run(control: SqlControl, args: argparse.Namespace) -> Outcome:
    if args.command == "pause":
        return control.pause(args.reason)
    if args.command == "reset":
        return control.request_reset()
    return control.resume(args.if_reason)
