"""The startup checks of demo mode (S14.6, S4.8): `settings_error` refuses a company other than
El Hornero (the reseed removes only its visitors), a model with no runtime price and a retention
other than the notice's; `template` refuses a template that names no active customer;
`model_url_error` refuses a model base URL that leaves this machine (log D134)."""

import ipaddress
from collections.abc import Mapping
from urllib.parse import urlsplit

from dale.apps.compose import resolve_customer
from dale.apps.demo import settings as demo_settings
from dale.apps.demo.prices import PRICES
from dale.apps.demo.settings import DemoSettings
from dale.brain.application.model_port import MODEL_SETTINGS, ModelSettings
from dale.channels.web.demo import NOTICE
from dale.erp_sim.infrastructure.seed.el_hornero import SLUG
from dale.erp_sim.public import ErpFacade, SessionCustomer

RETENTION = demo_settings.COUNTS["retention_days"][0]
MODEL_URL = "ANTHROPIC_BASE_URL"  # the SDK reads it itself; the adapter builds its client bare
PROXIES = tuple(  # the SDK follows them (`getproxies`), in either case
    form(f"{name}_proxy") for name in ("http", "https", "all") for form in (str.lower, str.upper)
)


def settings_error(
    company: str, demo: DemoSettings, settings: ModelSettings = MODEL_SETTINGS
) -> str | None:
    """Why demo mode must not start, checked before any engine is built."""
    if company != SLUG:  # the reseed removes only El Hornero's visitors
        return f"DALE_WEB_COMPANY must be {SLUG} in demo mode"
    if settings.model not in PRICES:  # S4.8
        return "the configured model has no runtime price entry"
    if demo.retention_days != NOTICE.retention_days:  # the notice states the retention
        return f"{RETENTION} must be {NOTICE.retention_days}, the notice's retention"
    return None


def template(erp: ErpFacade, company: str, code: str) -> SessionCustomer | tuple[int, str]:
    """The template customer (S14.6), or the exit code and message."""
    return resolve_customer(
        erp, company, code, not_found=f"{demo_settings.TEMPLATE} names no active customer"
    )


def model_url_error(env: Mapping[str, str]) -> str | None:
    """Why the model base URL is refused, or `None`. The SDK sends the demo key wherever this
    variable points, so a stray value would hand the key to another host (log D134): unset, or
    http(s) to `localhost` or a loopback address (the local run's model stub), and no proxy
    variable beside it, because a proxy would receive the key in clear."""
    if not (url := env.get(MODEL_URL, "")):
        return None
    if any(env.get(name) for name in PROXIES):
        return f"{MODEL_URL} must not be set together with a proxy variable in demo mode"
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        allowed = loopback and parts.scheme in ("http", "https")
    except ValueError:  # a malformed URL or a host that is not an address
        allowed = False
    return None if allowed else f"{MODEL_URL} must point at this machine in demo mode"
