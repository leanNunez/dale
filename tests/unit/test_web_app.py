"""The web composition root (D12, D17, W1): loopback only, one worker, no request timeout, the
settings, the start-up check of the customer, and the mapping of the runner's verdict onto the
web verdict."""

import inspect
import re
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, ClassVar, NoReturn, cast
from uuid import UUID

import pytest
import sqlalchemy as sa
import uvicorn
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from dale.apps import compose, web, web_demo
from dale.apps.demo import reset
from dale.apps.demo import settings as demo_settings
from dale.apps.demo.counters import SqlCounters
from dale.apps.verifier_runner import (
    TIMEOUT_SECONDS,
    Finding,
    StoredLine,
    StoredOrder,
    VerifierVerdict,
    unverifiable,
)
from dale.apps.web_demo import wiring
from dale.channels.web import app as app_module
from dale.channels.web import guard
from dale.channels.web.app import create_app
from dale.channels.web.conversations import PRESS_WAIT, InMemoryRegistry
from dale.channels.web.demo import NOTICE
from dale.channels.web.guard import RequestGuard
from dale.channels.web.registry import DemoRegistry
from dale.channels.web.request_log import RequestLog
from dale.erp_sim.public import ErpFacade, SessionCustomer
from dale.shared.errors import ErrorCode, Failure, Ok, Result
from dale.shared.ids import CompanyId, CustomerId
from dale.shared.money import Money
from tests.unit.channels.web.fakes import FakeBackend

REQUIRED = {
    "DALE_WEB_COMPANY": "el-hornero",
    "DALE_APP_DATABASE_URL": "postgresql+psycopg://app:s3cr3t@127.0.0.1/dale",
    "DALE_VERIFIER_DATABASE_URL": "postgresql+psycopg://verifier:s3cr3t@127.0.0.1/dale",
}
P, ORDER, C, ITEM = (UUID(int=n) for n in (1, 2, 3, 4))


def app_for(page: Path | None) -> ASGIApp:
    return create_app(
        web.settings(REQUIRED).allow, lambda: True, page, InMemoryRegistry(FakeBackend)
    )


def test_the_bind_host_is_loopback_and_nothing_changes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """S1.1: no flag and no other variable (ours or uvicorn's) moves the host off 127.0.0.1;
    only demo mode's `DALE_WEB_BIND` may (log D199)."""
    for name in ("DALE_WEB_HOST", "UVICORN_HOST", "HOST"):
        monkeypatch.setenv(name, "0.0.0.0")
    config = web.server_config(app_for(None), 8000)
    assert web.HOST == config.host == "127.0.0.1" and config.workers == 1
    assert web.settings(REQUIRED).host == web.HOST
    with pytest.raises(SystemExit) as exited:
        web.main(["--host", "0.0.0.0"])
    assert exited.value.code == 2


@pytest.mark.parametrize("value", ["0.0.0.0", "127.0.0.1", "", "s3cr3t"])
def test_local_mode_refuses_a_bind_setting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    """W1 (log D199): set at all, even to loopback, the host exits 2 naming only the variable."""
    for name, set_to in {**REQUIRED, "DALE_WEB_BIND": value}.items():
        monkeypatch.setenv(name, set_to)
    monkeypatch.delenv("DALE_WEB_MODE", raising=False)
    assert web.main([]) == 2
    assert capsys.readouterr().err == "DALE_WEB_BIND must not be set in local mode\n"


@pytest.mark.parametrize(
    ("value", "host"), [(None, "127.0.0.1"), ("", "127.0.0.1"), *[(h, h) for h in web.BINDS]]
)
def test_demo_mode_binds_loopback_by_default_or_every_interface(
    value: str | None, host: str
) -> None:
    env = {**REQUIRED, "DALE_WEB_MODE": "demo"}
    assert web.BINDS == ("127.0.0.1", "0.0.0.0")
    assert web.settings(env if value is None else {**env, "DALE_WEB_BIND": value}).host == host


@pytest.mark.parametrize("value", ["::", "0.0.0.0 ", "localhost", "192.0.2.1", "::1", "s3cr3t"])
def test_demo_mode_refuses_any_other_bind(value: str) -> None:
    env = {**REQUIRED, "DALE_WEB_MODE": "demo", "DALE_WEB_BIND": value}
    with pytest.raises(
        web.SettingsError, match=r"^DALE_WEB_BIND must be 127\.0\.0\.1 or 0\.0\.0\.0$"
    ):
        web.settings(env)


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_the_server_config_takes_the_bind_and_keeps_its_pins(host: str) -> None:
    config = web.server_config(app_for(None), 8000, host)
    assert (config.host, config.workers, config.proxy_headers) == (host, 1, False)
    assert config.server_header is False


def test_no_timeout_is_changed_from_uvicorn_defaults() -> None:
    """D17, B6: uvicorn has no request timeout, and the host sets none of its timeouts."""
    app = app_for(None)
    ours, default = web.server_config(app, 8000), uvicorn.Config(app)
    names = [n for n in inspect.signature(uvicorn.Config).parameters if n.startswith("timeout")]
    assert names and all(getattr(ours, n) == getattr(default, n) for n in names)
    assert not ours.proxy_headers


def test_nothing_bounds_a_request_so_it_outlives_the_verifier_timeout() -> None:
    """D17, B6, W13: uvicorn's timeouts cover idle connections, shutdown and worker health,
    never a running request; a new one in a uvicorn upgrade fails here. The app adds no
    middleware of its own, and the guard around it keeps no timer."""
    names = {n for n in inspect.signature(uvicorn.Config).parameters if "timeout" in n}
    assert names == {
        "ws_ping_timeout",
        "timeout_keep_alive",
        "timeout_notify",
        "timeout_graceful_shutdown",
        "timeout_worker_healthcheck",
    }
    app = app_for(None)
    assert isinstance(app, RequestGuard) and isinstance(app.app, FastAPI)
    assert app.app.user_middleware == []
    assert "timeout" not in inspect.getsource(guard).lower()


def test_the_settings_default_to_the_fixed_customer_and_loopback() -> None:
    s = web.settings(REQUIRED)
    assert (s.port, s.company, s.customer) == (8000, "el-hornero", "C-001")
    assert s.verifier_url == REQUIRED["DALE_VERIFIER_DATABASE_URL"]
    assert s.allow.hosts == {"127.0.0.1:8000", "localhost:8000"}
    assert s.allow.origins == {"http://127.0.0.1:8000", "http://localhost:8000"}


def test_extra_allowed_names_add_to_loopback() -> None:
    """W17, S8.4: the allow-list is configuration, comma-separated."""
    env = {**REQUIRED, "DALE_WEB_PORT": "8100", "DALE_WEB_CUSTOMER": "C-002"}
    env |= {"DALE_WEB_ALLOWED_HOSTS": "Dale.Test:8443, ,", "DALE_WEB_ALLOWED_ORIGINS": ""}
    s = web.settings(env)
    assert s.customer == "C-002" and "dale.test:8443" in s.allow.hosts
    assert s.allow.hosts >= {"127.0.0.1:8100", "localhost:8100"} and len(s.allow.hosts) == 3
    assert s.allow.origins == {"http://127.0.0.1:8100", "http://localhost:8100"}


@pytest.mark.parametrize(
    ("env", "error"),
    [
        ({}, "DALE_WEB_COMPANY, DALE_APP_DATABASE_URL, DALE_VERIFIER_DATABASE_URL must be set"),
        (
            {k: v for k, v in REQUIRED.items() if k != "DALE_VERIFIER_DATABASE_URL"},
            "DALE_VERIFIER_DATABASE_URL must be set",
        ),
        ({**REQUIRED, "DALE_WEB_PORT": "80a"}, "DALE_WEB_PORT must be a port number"),
        ({**REQUIRED, "DALE_WEB_PORT": "70000"}, "DALE_WEB_PORT must be a port number"),
        ({**REQUIRED, "DALE_WEB_PORT": "٨٠"}, "DALE_WEB_PORT must be a port number"),
        ({**REQUIRED, "DALE_WEB_PORT": "8" * 5000}, "DALE_WEB_PORT must be a port number"),
        ({**REQUIRED, "DALE_WEB_PAGE_DIR": __file__}, "DALE_WEB_PAGE_DIR must name a directory"),
    ],
)
def test_bad_settings_stop_the_host(env: dict[str, str], error: str) -> None:
    with pytest.raises(web.SettingsError, match=f"^{error}$"):
        web.settings(env)


def test_main_exits_2_without_its_variables(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    assert web.main([]) == 2
    assert capsys.readouterr().err.endswith("must be set\n")


class FakeErp:
    """erp_sim's port with one active customer, C-001 of el-hornero."""

    def find_customer(self, company_slug: str, customer_code: str) -> Result[SessionCustomer]:
        if (company_slug, customer_code) != ("el-hornero", "C-001"):
            return Failure(ErrorCode.CUSTOMER_NOT_FOUND)
        return Ok(SessionCustomer(CompanyId(UUID(int=7)), "El Hornero", CustomerId(UUID(int=8))))


class FakeServer:
    started: ClassVar[list[uvicorn.Config]] = []

    def __init__(self, config: uvicorn.Config) -> None:
        self.config = config

    def run(self) -> None:
        self.started.append(self.config)


@pytest.mark.parametrize(
    "env",
    [{"DALE_WEB_COMPANY": "nonexistent"}, {"DALE_WEB_CUSTOMER": "C-999"}],
    ids=["company", "customer"],
)
def test_an_unknown_company_or_customer_stops_the_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], env: dict[str, str]
) -> None:
    """D2 at start: the port answers both alike, so the message names both variables."""
    for name, value in {**REQUIRED, **env}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    FakeServer.started.clear()
    assert (
        web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 2
        and FakeServer.started == []
    )
    err = capsys.readouterr().err
    assert err == "DALE_WEB_COMPANY and DALE_WEB_CUSTOMER name no active customer\n"


def test_a_known_customer_starts_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    FakeServer.started.clear()
    assert web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 0
    assert [c.port for c in FakeServer.started] == [8000]


def test_the_database_engine_has_a_short_connect_timeout() -> None:
    """A black-holed database fails `/health` within seconds, closed (503)."""
    engine, seen = compose.app_engine(REQUIRED["DALE_APP_DATABASE_URL"]), dict[str, object]()

    @sa.event.listens_for(engine, "do_connect")
    def capture(dialect: object, record: object, args: object, params: dict[str, object]) -> None:
        seen.update(params)
        raise OSError("not connecting")

    with pytest.raises(OSError, match="not connecting"):
        engine.connect()
    assert seen["connect_timeout"] == compose.CONNECT_TIMEOUT == 3


def test_no_route_sends_a_cors_header(tmp_path: Path) -> None:
    """S1.2: the composed host, page included, never answers with Access-Control-*."""
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")
    app = app_for(tmp_path)
    headers = {"origin": "https://evil.example", "content-type": "application/json"}
    with TestClient(app, base_url="http://localhost:8000") as client:
        responses = [client.get(p, headers=headers) for p in ("/", "/health", "/v1/contract", "/x")]
        responses.append(client.post("/v1/contract", headers=headers))
        responses.append(client.options("/health", headers=headers))
    assert [r.status_code for r in responses] == [200, 200, 200, 404, 403, 403]
    assert not [h for r in responses for h in r.headers if h.lower().startswith("access-control")]


def stored(received: datetime, cents: int = 245_000) -> StoredOrder:
    line = StoredLine(
        product_id=ITEM, quantity=2, unit_price_cents=cents, line_total_cents=cents * 2
    )
    return StoredOrder(
        id=ORDER,
        proposal_id=P,
        customer_id=C,
        lines=(line,),
        total_cents=cents * 2,
        delivery_date=date(2026, 11, 20),
        received_at=received,
    )


def verified(order: StoredOrder) -> VerifierVerdict:
    found = Finding(kind="verified", proposal_id=P, order_id=ORDER, fields=())
    return VerifierVerdict(
        verdict="verified",
        reason="",
        findings=(found,),
        false_confirmations=0,
        unexpected_writes=0,
        stored_orders=(order,),
    )


def test_a_verified_verdict_carries_its_stored_order_in_money() -> None:
    """B17: `*_cents` become `Money`; the customer id is not carried."""
    shown = web.web_verdict(verified(stored(datetime(2026, 11, 19, 12, tzinfo=UTC))), P)
    assert (shown.verdict, shown.reason, shown.subject_proposal_id) == ("verified", "", P)
    [order] = shown.stored_orders
    assert (order.order_id, order.proposal_id, order.total) == (ORDER, P, Money(490_000))
    [line] = order.lines
    assert (line.product_id, line.quantity) == (ITEM, 2)
    assert (line.unit_price, line.line_total) == (Money(245_000), Money(490_000))
    assert shown.findings[0].kind == "verified" and shown.findings[0].order_id == ORDER


@pytest.mark.parametrize(
    ("reason", "shown"),
    [
        ("timeout", "timeout"),
        ("malformed_output", "malformed_output"),
        ("exit_3", "verifier_error"),
        ("OperationalError", "verifier_error"),
        ("verifier_failed", "verifier_error"),
    ],
)
def test_a_reason_outside_the_closed_set_becomes_verifier_error(reason: str, shown: str) -> None:
    """B25: the page can switch over every reason it can receive."""
    issued = web.web_verdict(unverifiable(reason), None)
    assert (issued.verdict, issued.reason, issued.stored_orders) == ("unverifiable", shown, ())


def test_a_verdict_the_web_type_cannot_carry_is_unverifiable() -> None:
    """Fail closed: a naive `received_at` is never shown as verified."""
    shown = web.web_verdict(verified(stored(datetime(2026, 11, 19, 12))), P)
    assert (shown.verdict, shown.reason, shown.findings) == ("unverifiable", "malformed_output", ())


def test_a_waiting_press_outlives_the_verifier_timeout() -> None:
    """B55: a press of the same id waits `PRESS_WAIT` for the running press, whose verifier
    gives up after its own timeout, so a slow verifier ends that press before the wait does."""
    assert TIMEOUT_SECONDS == 30 and PRESS_WAIT == 60 and TIMEOUT_SECONDS < PRESS_WAIT


DEMO = {
    "DALE_WEB_MODE": "demo",
    "DALE_DEMO_SESSION_SECRET": "k" * 32,
    "DALE_DEMO_TEMPLATE_CUSTOMER": "C-001",
    "DALE_DEMO_PRIVACY_CONTACT": "privacidad@example.com",
}


class ReadRecorder(dict[str, str]):
    """An environment that records every name read from it."""

    def __init__(self, env: dict[str, str]) -> None:
        super().__init__(env)
        self.read: set[str] = set()

    def get(self, key: str, default: object = None) -> object:  # type: ignore[override]
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key: str) -> str:
        self.read.add(key)
        return super().__getitem__(key)


def test_the_mode_is_local_and_the_page_the_checkout_one_by_default(tmp_path: Path) -> None:
    s = web.settings(REQUIRED)
    assert (s.mode, s.page) == ("local", web.PAGE)
    s = web.settings({**REQUIRED, "DALE_WEB_MODE": "demo", "DALE_WEB_PAGE_DIR": str(tmp_path)})
    assert (s.mode, s.page) == ("demo", tmp_path)


@pytest.mark.parametrize("mode", ["Demo", "production", " local"])
def test_an_unknown_mode_stops_the_host(mode: str) -> None:
    with pytest.raises(web.SettingsError, match=r"^DALE_WEB_MODE must be local or demo$"):
        web.settings({**REQUIRED, "DALE_WEB_MODE": mode})


def test_local_mode_reads_no_demo_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """S1.2: invalid demo values are never read; the host starts as in v0.2."""
    env = ReadRecorder({**REQUIRED, **DEMO, "DALE_WEB_MODE": "", "DALE_DEMO_DAILY_CAP_USD": "x"})
    web.settings(env)
    assert not {name for name in env.read if name.startswith("DALE_DEMO_")}

    def never(*_: object, **__: object) -> object:
        raise AssertionError("a demo setting was read in local mode")

    monkeypatch.setattr(demo_settings, "parse", never)
    monkeypatch.setattr(web_demo, "registry", never)  # no control, ledger or session
    for name in ("SqlControl", "SqlSpendLedger"):
        monkeypatch.setattr(wiring, name, never)
    monkeypatch.setattr(app_module, "SessionLayer", never)
    for name, value in {**REQUIRED, "DALE_DEMO_DAILY_CAP_USD": "x"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("DALE_WEB_MODE", raising=False)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    FakeServer.started.clear()
    built = served(monkeypatch)
    assert web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 0
    assert len(FakeServer.started) == 1
    [(registry, demo, key)] = built
    assert isinstance(registry, InMemoryRegistry) and (demo, key) == (None, None)


def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    """What `main` hands `create_app`: registry, notice, key, sink and the privacy contact."""
    built: list[tuple[object, ...]] = []

    def recorded(*args: Any) -> ASGIApp:
        built.append((args[3], *args[4:]))
        return create_app(*args)

    monkeypatch.setattr(web, "create_app", recorded)
    return built


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"DALE_DEMO_PRIVACY_CONTACT": ""}, "DALE_DEMO_PRIVACY_CONTACT must be set to an email"),
        ({"DALE_DEMO_DAILY_CAP_USD": "0"}, "DALE_DEMO_DAILY_CAP_USD must be an amount"),
        (
            {"DALE_DEMO_DRAIN_SECONDS": "155"},
            r"DALE_DEMO_DRAIN_SECONDS must be above max\(turn deadline",
        ),
        ({"DALE_WEB_PAGE_DIR": "/nonexistent/page"}, "DALE_WEB_PAGE_DIR must name a directory$"),
        ({"DALE_WEB_PAGE_DIR": ""}, "DALE_WEB_PAGE_DIR must name a directory$"),
        ({"DALE_WEB_COMPANY": "otra"}, "DALE_WEB_COMPANY must be el-hornero in demo mode$"),
        ({"DALE_DEMO_RETENTION_DAYS": "31"}, "DALE_DEMO_RETENTION_DAYS must be 30, the notice"),
        (
            {"ANTHROPIC_BASE_URL": "https://proxy.example.com"},
            "ANTHROPIC_BASE_URL must point at this machine in demo mode$",
        ),
        ({"DALE_WEB_BIND": "::"}, r"DALE_WEB_BIND must be 127\.0\.0\.1 or 0\.0\.0\.0$"),
        (
            {"DALE_DEMO_CLIENT_IP_HEADER": "X-Forwarded-For"},
            "DALE_DEMO_CLIENT_IP_HEADER must be CF-Connecting-IP or True-Client-IP$",
        ),
    ],
    ids=[
        "contact",
        "cap",
        "drain",
        "page",
        "default page",
        "company",
        "retention",
        "model url",
        "bind",
        "ip header",
    ],
)
def test_demo_mode_exits_2_before_it_builds_anything(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    change: dict[str, str],
    error: str,
) -> None:
    def never(*_: object, **__: object) -> NoReturn:
        raise AssertionError("built in demo mode")

    for name, value in {**REQUIRED, **DEMO, "DALE_WEB_PAGE_DIR": str(tmp_path), **change}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(web, "PAGE", tmp_path / "unbuilt")  # unset: the checkout's, missing
    monkeypatch.setattr(web, "app_engine", never)
    monkeypatch.setattr(uvicorn, "Server", never)
    assert web.main([], erp=never) == 2
    err = capsys.readouterr().err
    assert re.match(error, err) and err.count("\n") == 1 and "k" * 32 not in err
    assert "/nonexistent" not in err and str(tmp_path) not in err


def demo_env(monkeypatch: pytest.MonkeyPatch, page: Path, **change: str) -> None:
    for name, value in {**REQUIRED, **DEMO, "DALE_WEB_PAGE_DIR": str(page), **change}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    FakeServer.started.clear()


def test_demo_mode_refuses_a_missing_template(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:  # S14.6
    def never(*_: object, **__: object) -> NoReturn:
        raise AssertionError("built with no template")

    demo_env(monkeypatch, tmp_path, DALE_DEMO_TEMPLATE_CUSTOMER="C-999")
    monkeypatch.setattr(web_demo, "registry", never)
    assert web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 2
    assert capsys.readouterr().err == "DALE_DEMO_TEMPLATE_CUSTOMER names no active customer\n"
    assert FakeServer.started == []


def test_demo_mode_serves_a_demo_registry_with_the_notice_and_the_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:  # log D78, D94, D100
    def never(*_: object, **__: object) -> NoReturn:
        raise AssertionError("a local piece was built in demo mode")

    demo_env(monkeypatch, tmp_path)
    for name in ("InMemoryRegistry", "backends"):
        monkeypatch.setattr(web, name, never)
    asked: list[dict[str, Any]] = []
    real = web_demo.registry

    def registry(*args: Any, **kwargs: Any) -> DemoRegistry:
        asked.append(kwargs)
        return real(*args, **kwargs)

    stores: list[tuple[Any, ...]] = []

    def store(*args: Any) -> SqlCounters:
        stores.append(args)
        return SqlCounters(*args)

    ticks: list[reset.Scheduler] = []
    monkeypatch.setattr(web_demo, "registry", registry)
    monkeypatch.setattr(wiring, "SqlCounters", store)
    monkeypatch.setattr(reset.Scheduler, "tick", lambda found: ticks.append(found))  # no SQL
    built = served(monkeypatch)
    assert web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 0
    [scheduler] = ticks  # started on the served registry, stopped when the server returned
    assert scheduler.drain is built[0][0] and not scheduler.alive()
    [(found, demo, key, sink, contact, header)] = built
    assert isinstance(found, DemoRegistry) and (demo, key, header) == (NOTICE, b"k" * 32, None)
    assert contact == DEMO["DALE_DEMO_PRIVACY_CONTACT"]  # DD41: from the settings only
    assert isinstance(sink, web_demo.Transcripts) and sink.failures == 0  # O9, log D103
    [config] = FakeServer.started  # the request log line is outermost (design §12, log D105)
    assert isinstance(config.app, RequestLog) and config.app._cost is web_demo.cost_of
    assert config.host == "127.0.0.1"  # the default bind (log D199)
    [kwargs] = asked  # production counts with the daily SQL counters (log D100)
    assert "counters" not in kwargs and kwargs["alive"] == scheduler.alive  # step 6 reads it
    assert inspect.signature(real).parameters["counters"].default is None
    [(engine, settings, _)] = stores
    assert isinstance(engine, sa.Engine) and settings.session_secret == b"k" * 32


def test_demo_mode_serves_on_its_bind_and_counts_by_its_client_ip_header(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:  # log D199, D204: behind Render's proxy
    demo_env(
        monkeypatch,
        tmp_path,
        DALE_WEB_BIND="0.0.0.0",
        DALE_DEMO_CLIENT_IP_HEADER="cf-CONNECTING-ip",
    )
    monkeypatch.setattr(reset.Scheduler, "tick", lambda found: None)  # no SQL
    built = served(monkeypatch)
    assert web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 0
    [config] = FakeServer.started
    assert (config.host, config.workers, config.proxy_headers) == ("0.0.0.0", 1, False)
    assert built[0][5] == "cf-connecting-ip"


def test_a_demo_scheduler_that_does_not_start_stops_the_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:  # design §6: no heartbeat, sweep or purge would ever run
    class Unstartable(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    demo_env(monkeypatch, tmp_path)
    monkeypatch.setattr(reset, "Thread", Unstartable)
    assert web.main([], erp=lambda engine: cast(ErpFacade, FakeErp())) == 2
    assert capsys.readouterr().err == "the demo scheduler did not start\n"
    assert FakeServer.started == []


def test_an_unset_page_dir_keeps_v02_in_local_mode() -> None:
    assert web.settings({**REQUIRED, "DALE_WEB_PAGE_DIR": ""}).page == web.PAGE
