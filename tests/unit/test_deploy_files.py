"""The packaging files (slice 14; design §9, DD44; log D71): text checks over the Dockerfile,
the Compose file, the Caddyfile, the allow-list and the database init script. No Docker runs."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
APP_IMAGE = "${DALE_IMAGE:?set DALE_IMAGE to the released image, by digest}"


def text(name: str) -> str:
    return (ROOT / name).read_text()


def lines(name: str) -> list[str]:
    """The lines of a file without comments or blanks, each one stripped."""
    stripped = (line.strip() for line in text(name).splitlines())
    return [line for line in stripped if line and not line.startswith("#")]


@pytest.fixture(scope="module")
def services() -> dict[str, dict[str, Any]]:
    loaded = yaml.safe_load(text("deploy/compose.yml"))
    assert isinstance(loaded, dict)
    return dict(loaded["services"])


def test_only_the_database_publishes_a_port_and_only_on_loopback(
    services: dict[str, dict[str, Any]],
) -> None:
    assert services["db"]["ports"] == ["127.0.0.1:5432:5432"]
    assert [name for name, service in services.items() if "ports" in service] == ["db"]
    assert "network_mode" not in services["db"]


def test_the_app_is_hardened_on_the_host_network(services: dict[str, dict[str, Any]]) -> None:
    app = services["app"]
    assert app["network_mode"] == "host"
    assert app["read_only"] is True
    assert app["cap_drop"] == ["ALL"]
    assert app["security_opt"] == ["no-new-privileges:true"]
    assert app["stop_grace_period"] == "270s"
    assert app["env_file"] == ["/etc/dale/app.env"]
    assert app["logging"] == {
        "driver": "json-file",
        "options": {"max-size": "10m", "max-file": "5"},
    }


def test_migrate_runs_only_under_the_ops_profile_with_the_owner_file(
    services: dict[str, dict[str, Any]],
) -> None:
    migrate = services["migrate"]
    assert migrate["profiles"] == ["ops"]
    assert migrate["env_file"] == ["/etc/dale/owner.env"]
    assert migrate["command"] == ["alembic", "upgrade", "head"]
    assert migrate["network_mode"] == "host"
    assert migrate["image"] == services["app"]["image"]
    assert "profiles" not in services["app"]


def test_every_env_file_is_in_the_root_only_directory(
    services: dict[str, dict[str, Any]],
) -> None:
    paths = {path for service in services.values() for path in service.get("env_file", [])}
    assert paths == {"/etc/dale/app.env", "/etc/dale/owner.env", "/etc/dale/db.env"}


def test_every_image_is_pinned_by_digest(services: dict[str, dict[str, Any]]) -> None:
    assert DIGEST.search(services["db"]["image"])
    # The released image is a digest the deploy script passes in: no tag, and no default.
    assert services["app"]["image"] == APP_IMAGE
    froms = [line.split()[1] for line in lines("Dockerfile") if line.startswith("FROM ")]
    assert len(froms) == 4
    assert all(DIGEST.search(image) for image in froms)


def test_the_database_is_initialised_from_the_repository_files(
    services: dict[str, dict[str, Any]],
) -> None:
    mounts = services["db"]["volumes"]
    assert "./db/init.sh:/docker-entrypoint-initdb.d/10-dale.sh:ro" in mounts
    assert "../db/roles.sql:/dale/roles.sql:ro" in mounts
    assert services["db"]["env_file"] == ["/etc/dale/db.env"]


def test_the_init_script_runs_the_roles_and_reads_passwords_from_the_environment() -> None:
    script = text("deploy/db/init.sh")
    assert script.startswith("#!/bin/sh\n")
    assert "set -eu" in script
    assert "-f /dale/roles.sql" in script
    assert "createdb" in script and "--owner=dale_owner" in script
    for name in ("OWNER", "APP", "VERIFIER"):
        assert f"\\getenv {name.lower()}_password DALE_{name}_PASSWORD" in script
        assert f":'{name.lower()}_password'" in script


def test_the_caddyfile_serves_the_domain_over_https_with_the_exposure_settings() -> None:
    body = lines("deploy/Caddyfile")
    assert "{$DALE_DOMAIN} {" in body  # the one site; the global options come first
    assert 'header Strict-Transport-Security "max-age=31536000"' in body
    assert "request_body {" in body
    assert "max_size 16KB" in body
    assert body.count("reverse_proxy 127.0.0.1:8000") == 1
    for banned in ("timeout", "read_timeout", "write_timeout", "dial_timeout"):
        assert not any(banned in line for line in body)


def test_the_caddyfile_turns_the_admin_api_off() -> None:
    """Log D173: the app runs on the host network, so Caddy's admin API on `localhost:2019`
    would let it rewrite the proxy; the global options turn it off."""
    body = lines("deploy/Caddyfile")
    head = body[: body.index("{$DALE_DOMAIN} {")]
    assert head[0] == "{" and "admin off" in head
    assert sum(line.split()[0] == "admin" for line in body) == 1


def test_the_caddyfile_forwards_no_client_address_header_and_trusts_no_proxy() -> None:
    """Log D71: the last `X-Forwarded-For` element must always be Caddy's own peer."""
    body = " ".join(lines("deploy/Caddyfile")).lower()
    assert "trusted_proxies" not in body
    assert "header_up" not in body
    for name in ("x-forwarded-for", "x-real-ip", "forwarded"):
        assert name not in body


def test_the_caddyfile_logs_no_client_address_or_header() -> None:
    """The privacy page promises that no IP or user agent is stored (log D132). There is no
    access log, and the default logger, which writes the request on a 502 or an aborted
    response, drops the client address, port and headers from every entry."""
    body = lines("deploy/Caddyfile")
    site = body.index("{$DALE_DOMAIN} {")
    assert not any(line.split()[0] == "log" for line in body[site:])
    head = body[:site]
    assert head[:4] == ["{", "log default {", "format filter {", "wrap json"]
    for field in ("remote_ip", "remote_port", "client_ip", "headers"):
        assert f"request>{field} delete" in head


def test_the_image_runs_as_the_unprivileged_user_with_the_page_in_it() -> None:
    body = lines("Dockerfile")
    assert body[-1].startswith("CMD ") and '"dale.apps.web"' in body[-1]
    assert "USER 10001:10001" in body
    assert body.index("USER 10001:10001") < len(body) - 1
    assert "ENV DALE_WEB_PAGE_DIR=/app/page" in body
    assert "COPY --from=page /app/apps/web/dist /app/page" in body
    assert not any(line.startswith(("ADD ", "COPY . ")) for line in body)


def test_the_image_installs_from_the_lockfile_without_dev_dependencies() -> None:
    syncs = [line for line in lines("Dockerfile") if "uv sync" in line]
    assert syncs
    assert all("--locked" in s and "--no-dev" in s and "--no-editable" in s for s in syncs)
    assert any(line.startswith("RUN npm ci --ignore-scripts") for line in lines("Dockerfile"))


def test_the_build_context_is_an_allow_list() -> None:
    rules = lines(".dockerignore")
    assert rules[0] == "*"
    allowed = [rule[1:] for rule in rules if rule.startswith("!")]
    assert {"pyproject.toml", "uv.lock", "src", "migrations", "db/roles.sql"} <= set(allowed)
    assert not any(".env" in rule or ".git" in rule or "evals" in rule for rule in allowed)
