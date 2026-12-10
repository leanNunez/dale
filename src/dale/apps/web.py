"""Composition root of the web host (design §4.2, D12, D17): `DALE_WEB_COMPANY=el-hornero
python -m dale.apps.web`. It serves the API and the built page on `127.0.0.1`, with one uvicorn
worker, because conversation state lives in memory. Only demo mode's `DALE_WEB_BIND` changes the
bind address, to `0.0.0.0` behind Render's proxy (log D199); local mode refuses the variable
(exit 2), and no flag or other variable changes it. No request timeout is configured (B6, B61):
a sync turn cannot be cancelled, so the brain bounds it instead, at its deadline plus one tool
round of statements under the statement timeout plus the 30 s verifier (ADR 0011).

Settings come from the environment: `DALE_WEB_PORT` (default 8000), `DALE_WEB_COMPANY`,
`DALE_WEB_CUSTOMER` (the fixed seeded customer, default `C-001`), `DALE_APP_DATABASE_URL`, and
extra allowed names in `DALE_WEB_ALLOWED_HOSTS` and `DALE_WEB_ALLOWED_ORIGINS` (comma-separated;
the loopback names on the port are always allowed), and `DALE_TURN_DEADLINE_SECONDS` (default
90; at or below the verifier's 30 s the host exits 2, R9 S9.11). The company and the customer are
resolved through `erp_sim.public` at start, so a wrong one stops the host (exit 2) before it serves.
`DALE_VERIFIER_DATABASE_URL` is required: the verifier process runs as that read-only role after
every press and after a turn that showed a confirmation (W13). Each conversation gets its own
composed backend and model (`backends`). `DALE_WEB_PAGE_DIR` names the built page (default: the
source checkout's).

`DALE_WEB_MODE` is `local` (default: v0.2 behavior; no demo setting, control row, ledger or
session is read, O1 S1.2) or `demo` (DD26). Demo mode checks every `DALE_DEMO_*` setting, the
page directory, `web_demo.settings_error` and `web_demo.model_url_error` (a model base URL must
be loopback, log D134) before it builds anything, then the template
customer instead of `DALE_WEB_CUSTOMER`, and serves `web_demo.registry` with the notice and the
session secret and the transcript sink; any failure exits 2 (1 when the database is unreadable).

`web_verdict` maps the runner's verdict onto the channel's own `VerdictIssued`, which the web
channel cannot build itself because it never imports `dale.apps` (import contract 11).
`ComposedBackend` is the channel's `WebBackend` over one composed conversation (B44, B55)."""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final, cast, get_args
from uuid import UUID

import sqlalchemy as sa
import uvicorn
from starlette.types import ASGIApp

from dale.apps import verifier_runner, web_demo
from dale.apps.compose import (
    DEFAULT_TURN_SECONDS,
    ChannelBackend,
    TurnDeadlineError,
    Verifier,
    app_engine,
    compose,
    resolve_customer,
    turn_deadline,
)
from dale.apps.demo import settings as demo_settings
from dale.apps.demo.reset import Scheduler, SchedulerError
from dale.apps.demo.settings import DemoSettings
from dale.apps.env import names, whole_number
from dale.apps.verifier_runner import StoredOrder, VerifierVerdict, run_verifier
from dale.brain.application.model_port import ModelPort
from dale.brain.application.take_turn import TurnResult
from dale.brain.infrastructure.anthropic_model import AnthropicModel
from dale.channels.web import contract
from dale.channels.web.app import Ready, create_app
from dale.channels.web.contract import VerdictIssued, VerdictReason
from dale.channels.web.conversations import (
    PRESS_WAIT,
    BackendUnavailableError,
    InMemoryRegistry,
    WebBackend,
)
from dale.channels.web.demo import NOTICE
from dale.channels.web.guard import AllowList
from dale.channels.web.request_log import RequestLog
from dale.erp_sim.infrastructure.facade import SqlErpFacade
from dale.erp_sim.public import ErpFacade
from dale.shared.clock import Clock, SystemClock
from dale.shared.customer_input import CustomerText, KeyPress
from dale.shared.errors import Failure
from dale.shared.ids import ProductId
from dale.shared.money import Money
from dale.shared.shown_events import ShownEvent, ShownLine

HOST: Final = "127.0.0.1"
BIND_VARIABLE, BINDS = "DALE_WEB_BIND", (HOST, "0.0.0.0")  # log D199: demo mode only
CHANNEL: Final = "web"
PORT_VARIABLE, DEFAULT_PORT, MAX_PORT = "DALE_WEB_PORT", 8000, 65535
COMPANY_VARIABLE, URL_VARIABLE = "DALE_WEB_COMPANY", "DALE_APP_DATABASE_URL"
CUSTOMER_VARIABLE, DEFAULT_CUSTOMER = "DALE_WEB_CUSTOMER", "C-001"
HOSTS_VARIABLE, ORIGINS_VARIABLE = "DALE_WEB_ALLOWED_HOSTS", "DALE_WEB_ALLOWED_ORIGINS"
MODE_VARIABLE, MODES, PAGE_VARIABLE = "DALE_WEB_MODE", ("local", "demo"), "DALE_WEB_PAGE_DIR"
REQUIRED = (COMPANY_VARIABLE, URL_VARIABLE, verifier_runner.URL_VARIABLE)
PAGE = Path(__file__).resolve().parents[3] / "apps" / "web" / "dist"  # in a source checkout
REASONS: Final = frozenset(get_args(VerdictReason))


class StartupError(Exception):
    """The host refuses to start: `main` prints the message to stderr and exits with the code.
    The message names a variable or a catalog code, never a value from the environment."""

    def __init__(self, exit_code: int, message: str) -> None:
        super().__init__(message)
        self.exit_code, self.message = exit_code, message


class SettingsError(StartupError, ValueError):
    """A setting is missing or invalid: exit 2."""

    def __init__(self, message: str) -> None:
        super().__init__(2, message)


@dataclass(frozen=True)
class WebSettings:
    port: int
    company: str
    customer: str
    database_url: str
    verifier_url: str
    allow: AllowList
    turn_seconds: float = DEFAULT_TURN_SECONDS
    mode: str = "local"
    page: Path = PAGE
    host: str = HOST


def settings(env: Mapping[str, str]) -> WebSettings:
    if missing := [name for name in REQUIRED if not env.get(name)]:
        raise SettingsError(f"{', '.join(missing)} must be set")
    if (mode := env.get(MODE_VARIABLE) or MODES[0]) not in MODES:
        raise SettingsError(f"{MODE_VARIABLE} must be {' or '.join(MODES)}")
    if mode == "local" and BIND_VARIABLE in env:
        raise SettingsError(f"{BIND_VARIABLE} must not be set in local mode")
    if (host := env.get(BIND_VARIABLE) or HOST) not in BINDS:
        raise SettingsError(f"{BIND_VARIABLE} must be {' or '.join(BINDS)}")
    page = Path(env[PAGE_VARIABLE]) if env.get(PAGE_VARIABLE) else PAGE
    if env.get(PAGE_VARIABLE) and not page.is_dir():  # unset: v0.2, no page if none is built
        raise SettingsError(f"{PAGE_VARIABLE} must name a directory")
    if (port := whole_number(env, PORT_VARIABLE, DEFAULT_PORT, MAX_PORT, max_chars=5)) is None:
        raise SettingsError(f"{PORT_VARIABLE} must be a port number")
    hosts, origins = names(env, HOSTS_VARIABLE), names(env, ORIGINS_VARIABLE)
    customer = env.get(CUSTOMER_VARIABLE) or DEFAULT_CUSTOMER
    allow = AllowList.loopback(port, hosts, origins)
    urls = env[URL_VARIABLE], env[verifier_runner.URL_VARIABLE]
    try:
        seconds = turn_deadline(env)
    except TurnDeadlineError as error:
        raise SettingsError(str(error)) from error
    found = (port, env[COMPANY_VARIABLE], customer, *urls, allow, seconds, mode, page, host)
    return WebSettings(*found)


def demo_config(env: Mapping[str, str], config: WebSettings) -> DemoSettings:
    """The demo settings, or a `StartupError` (exit 2) saying why demo mode does not start;
    nothing is built before this."""
    try:
        demo = demo_settings.parse(env, turn_seconds=config.turn_seconds, press_wait=PRESS_WAIT)
    except demo_settings.DemoSettingsError as error:
        raise SettingsError(str(error)) from error
    if not config.page.is_dir():
        raise SettingsError(f"{PAGE_VARIABLE} must name a directory")
    if refused := web_demo.settings_error(config.company, demo) or web_demo.model_url_error(env):
        raise SettingsError(refused)
    return demo


def startup_error(erp: ErpFacade, config: WebSettings) -> StartupError | None:
    """The configured customer through erp_sim's port (D2), or why the host does not start. The
    port answers an unknown company and an unknown customer alike, so both variables are named."""
    named = f"{COMPANY_VARIABLE} and {CUSTOMER_VARIABLE} name no active customer"
    found = resolve_customer(erp, config.company, config.customer, not_found=named)
    return StartupError(*found) if isinstance(found, tuple) else None


def sql_erp(engine: sa.Engine) -> ErpFacade:
    return SqlErpFacade(engine, SystemClock())


def web_verdict(verdict: VerifierVerdict, subject: UUID | None) -> VerdictIssued:
    """Cents become `Money`; a reason outside the closed set (`exit_<n>`, an exception class
    name) becomes `verifier_error`. A verdict the web type cannot carry is `unverifiable`."""
    reason = verdict.reason if verdict.reason in REASONS else "verifier_error"
    try:
        return VerdictIssued(
            subject_proposal_id=subject,
            verdict=verdict.verdict,
            reason=cast(VerdictReason, reason),
            false_confirmations=verdict.false_confirmations,
            unexpected_writes=verdict.unexpected_writes,
            findings=tuple(contract.Finding(**f.model_dump()) for f in verdict.findings),
            stored_orders=tuple(_stored(order) for order in verdict.stored_orders),
        )
    except (ValueError, TypeError):  # a naive `received_at`, negative cents
        logging.getLogger(__name__).warning("verdict not shown as received", exc_info=True)
        counts = {"false_confirmations": 0, "unexpected_writes": 0}
        return VerdictIssued(
            subject_proposal_id=subject,
            verdict="unverifiable",
            reason="malformed_output",
            findings=(),
            stored_orders=(),
            **counts,
        )


def _stored(order: StoredOrder) -> contract.StoredOrder:
    lines = tuple(
        ShownLine(
            ProductId(line.product_id),
            line.quantity,
            Money(line.unit_price_cents),
            Money(line.line_total_cents),
        )
        for line in order.lines
    )
    return contract.StoredOrder(
        order_id=order.id,
        proposal_id=order.proposal_id,
        lines=lines,
        total=Money(order.total_cents),
        delivery_date=order.delivery_date,
        received_at=order.received_at,
    )


class ComposedBackend:
    """The channel's `WebBackend` over one composed conversation: its own `TakeTurn`, never
    shared with another conversation (B55). A turn returns its whole result, trace and failure
    included; a verdict is the runner's, mapped by `web_verdict` (B44)."""

    def __init__(self, backend: ChannelBackend) -> None:
        self._backend = backend

    @property
    def brain_conversation_id(self) -> UUID:
        return self._backend.session.conversation_id

    def take_turn(self, said: CustomerText) -> TurnResult:
        self._backend.take_turn(said)
        return self._backend.turns.pop()  # the harness keeps them; a page conversation need not

    def confirm(self, press: KeyPress) -> ShownEvent:
        return self._backend.confirm(press)

    def verify(self, shown: Sequence[ShownEvent], subject: UUID | None) -> VerdictIssued:
        return web_verdict(self._backend.verify(shown), subject)


def backends(
    engine: sa.Engine,
    company: str,
    customer: str,
    model: Callable[[], ModelPort],
    clock: Clock,
    verifier: Verifier,
    turn_seconds: float | None = None,
) -> Callable[[], WebBackend]:
    """A fresh backend for each new conversation, on the `web` channel. A customer that cannot
    be resolved now (the database is down) creates no conversation."""

    def build() -> WebBackend:
        composed = compose(
            engine,
            company,
            customer,
            model,
            clock,
            verifier=verifier,
            channel=CHANNEL,
            turn_seconds=turn_seconds,
        )
        if isinstance(composed, Failure):
            raise BackendUnavailableError(composed.code)
        return ComposedBackend(composed.value)

    return build


def database_ready(engine: sa.Engine) -> Ready:
    """The health probe (D25); the route treats a raised error as not ready."""

    def ready() -> bool:
        with engine.connect() as conn:
            return bool(conn.execute(sa.text("SELECT 1")).scalar_one() == 1)

    return ready


def server_config(app: ASGIApp, port: int, host: str = HOST) -> uvicorn.Config:
    """Loopback unless demo mode set the bind, one worker, no proxy headers; every timeout left
    at uvicorn's default, none of which bounds a request (D17)."""
    return uvicorn.Config(
        app, host=host, port=port, workers=1, proxy_headers=False, server_header=False
    )


def main(argv: Sequence[str] | None = None, erp: Callable[[sa.Engine], ErpFacade] = sql_erp) -> int:
    argparse.ArgumentParser(prog="dale-web", description="Serves Dale.").parse_args(argv)
    try:
        config = settings(os.environ)
        demo = demo_config(os.environ, config) if config.mode == "demo" else None
    except StartupError as error:
        print(error.message, file=sys.stderr)
        return error.exit_code
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    engine = app_engine(config.database_url)
    ticks: Scheduler | None = None
    try:
        app, ticks = served_app(engine, erp(engine), config, demo)
        uvicorn.Server(server_config(app, config.port, config.host)).run()
    except StartupError as error:
        print(error.message, file=sys.stderr)
        return error.exit_code
    finally:
        # Stop, then dispose: `stop` ends a drain wait or a purge between batches. On SIGTERM
        # uvicorn re-raises the signal once it has shut down; in the container this process is
        # PID 1, whose default SIGTERM action is ignored, so this block runs. Elsewhere the
        # process ends there, and Postgres rolls back whatever the tick had open.
        if ticks is not None:
            ticks.stop()
        engine.dispose()
    return 0


def served_app(
    engine: sa.Engine, erp: ErpFacade, config: WebSettings, demo: DemoSettings | None
) -> tuple[ASGIApp, Scheduler | None]:
    """The guarded app of either mode and, in demo mode, its started scheduler (design §6), or a
    `StartupError` from a failed start check: a scheduler that does not start exits 2."""
    verifier = partial(run_verifier, database_url=config.verifier_url)
    clock, seconds, ready = SystemClock(), config.turn_seconds, database_ready(engine)
    if demo is None:
        if failed := startup_error(erp, config):
            raise failed
        build = backends(
            engine, config.company, config.customer, AnthropicModel, clock, verifier, seconds
        )
        local = create_app(config.allow, ready, config.page, InMemoryRegistry(build), None, None)
        return local, None
    who = web_demo.template(erp, config.company, demo.template_customer)
    if isinstance(who, tuple):
        raise StartupError(*who)
    sink = web_demo.transcripts(engine, demo, clock)
    ticks = web_demo.scheduler(engine, demo, clock, sink)
    found = web_demo.registry(
        engine, demo, who, ComposedBackend, verifier, seconds, clock, alive=ticks.alive
    )
    app = create_app(
        config.allow,
        ready,
        config.page,
        found,
        NOTICE,
        demo.session_secret,
        sink,
        demo.privacy_contact,
        demo.client_ip_header,
    )
    try:
        ticks.start(found)
    except SchedulerError as error:
        raise StartupError(2, str(error)) from None
    return RequestLog(app, web_demo.cost_of), ticks  # one JSON line per `/v1` request (D105)


if __name__ == "__main__":
    sys.exit(main())
