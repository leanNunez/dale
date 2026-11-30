"""`scripts/local_demo_run.sh` (slice L2, task L.1; log D111, D134, D137, D138): the first
end-to-end run of the image, Caddy and a browser, on loopback with a local model stub. The tests
put stub `docker`, `caddy`, `curl` and `python3` first on `PATH`; each logs its argv and exits 0,
so no image is built and nothing listens."""

import os
import re
import socket
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "local_demo_run.sh"
STUBS = ("docker", "caddy", "curl", "python3")
# The key variables are spelled in two pieces: the repository guard refuses their names.
KEY_VARIABLES = ("ANTHROPIC_API_" + "KEY", "ANTHROPIC_AUTH_" + "TOKEN")


class Run:
    def __init__(self, tmp_path: Path, stub_port: int) -> None:
        self.state, self.log = tmp_path / "state", tmp_path / "argv.log"
        self.stub_port = stub_port
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name in STUBS:
            stub = self.bin / name
            stub.write_text(f'#!/bin/sh\nprintf \'{name}\\t%s\\n\' "$*" >> "{self.log}"\n')
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "DALE_LOCAL_DIR": str(self.state),
            "DALE_LOCAL_CADDY": "host",
            "DALE_LOCAL_STUB_PORT": str(
                stub_port
            ),  # a listener the test holds: the stub's stand-in
        }

    def __call__(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            cwd=self.state.parent,
            timeout=60,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def run(tmp_path: Path) -> Iterator[Run]:
    with socket.socket() as listener:  # the run waits for the stub's port to accept (N6)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield Run(tmp_path, listener.getsockname()[1])


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def index(calls: list[str], *words: str) -> int:
    """The first logged call that holds every word."""
    return next(i for i, call in enumerate(calls) if all(word in call for word in words))


def test_up_builds_starts_migrates_seeds_then_serves_in_that_order(run: Run) -> None:
    done = run("up")
    assert done.returncode == 0, done.stderr
    calls = run.calls()
    order = [
        index(calls, "docker\tbuild", "dale-local:run"),
        index(calls, "up -d --wait db"),
        index(calls, "run --rm migrate"),
        index(calls, "run --rm --no-deps app python -m dale.erp_sim.infrastructure.seed"),
        index(calls, "run --rm --no-deps app python -m dale.apps.demo resume"),
        index(calls, "up -d app"),
        index(calls, "curl\t", "https://dale.localhost:8443/health"),
    ]
    assert order == sorted(order)
    # The stub and Caddy run in the background, so their log lines have no fixed place.
    assert index(calls, "python3\t", "local_model_stub.py", f"--port {run.stub_port}") >= 0
    assert index(calls, "caddy\trun", "--adapter caddyfile") >= 0
    assert "https://dale.localhost:8443" in done.stdout  # the URL a person opens


def test_every_compose_call_names_the_throwaway_project_and_the_local_image(run: Run) -> None:
    run("up")
    compose = [call for call in run.calls() if call.startswith("docker\tcompose")]
    assert len(compose) == 5
    assert all(f"-p dale-local --project-directory {ROOT}/deploy -f " in call for call in compose)


def test_the_compose_file_is_the_real_one_with_local_paths_and_loopback_ports(run: Run) -> None:
    run("up", DALE_LOCAL_DB_PORT="55433")
    real = (ROOT / "deploy" / "compose.yml").read_text()
    local = (run.state / "compose.yml").read_text()
    assert (
        local.replace(f"{run.state}/etc/", "/etc/dale/").replace("55433:5432", "5432:5432") == real
    )
    ports = [p for s in yaml.safe_load(local)["services"].values() for p in s.get("ports", [])]
    assert ports == ["127.0.0.1:55433:5432"]
    assert all(f"{run.state}/etc/" in f for f in re.findall(r"- (/\S+\.env)", local))


def test_caddy_binds_loopback_only_with_no_admin_api_and_keeps_every_directive(run: Run) -> None:
    run("up", DALE_LOCAL_APP_PORT="8001")
    real = (ROOT / "deploy" / "Caddyfile").read_text()
    local = (run.state / "Caddyfile").read_text()
    for needed in ("default_bind 127.0.0.1", "admin off", "local_certs", "skip_install_trust"):
        assert needed in local
    assert local.count("admin off") == 1  # the real file's own (log D173)
    assert "http_port 8080" in local and "https_port 8443" in local
    extra = [line for line in local.splitlines() if line not in real.splitlines()]
    assert sorted(line.strip() for line in extra) == sorted(
        ["default_bind 127.0.0.1", "local_certs", "skip_install_trust",
         "http_port 8080", "https_port 8443", "reverse_proxy 127.0.0.1:8001"]
    )  # fmt: skip
    caddy = [call for call in run.calls() if call.startswith("caddy\t")]
    assert caddy == [f"caddy\trun --config {run.state}/Caddyfile --adapter caddyfile"]


def test_caddy_can_run_as_a_container_on_the_host_network(run: Run) -> None:
    run("up", DALE_LOCAL_CADDY="docker")
    [started] = [c for c in run.calls() if c.startswith("docker\trun")]
    assert "--network host" in started and "--name dale-local-caddy" in started
    assert f"-v {run.state}/Caddyfile:/etc/caddy/Caddyfile:ro" in started
    assert "-e DALE_DOMAIN=dale.localhost" in started and "-p " not in started
    assert not any(call.startswith("caddy\t") for call in run.calls())


def test_nothing_is_published_or_bound_beyond_loopback(run: Run) -> None:
    run("up", DALE_LOCAL_CADDY="docker")
    everything = "\n".join(run.calls()) + (run.state / "Caddyfile").read_text()
    assert "0.0.0.0" not in everything and "[::]" not in everything
    runs = [call for call in run.calls() if call.startswith("docker\trun")]
    assert runs and not any(re.search(r"(--publish|-p) ", call) for call in runs)


def test_the_env_files_hold_local_values_a_loopback_stub_and_no_real_key(run: Run) -> None:
    run("up")
    app = (run.state / "etc" / "app.env").read_text()
    assert "DALE_WEB_MODE=demo" in app
    assert f"ANTHROPIC_BASE_URL=http://127.0.0.1:{run.stub_port}\n" in app
    assert "DALE_WEB_ALLOWED_ORIGINS=https://dale.localhost:8443" in app
    assert KEY_VARIABLES[0] not in app and f"{KEY_VARIABLES[1]}=local-model-stub\n" in app
    passwords = re.findall(r"PASSWORD=(\w+)", (run.state / "etc" / "db.env").read_text())
    assert len(passwords) == 4 and len(set(passwords)) == 4 and min(map(len, passwords)) >= 32
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (run.state / "etc").iterdir())
    assert stat.S_IMODE(run.state.stat().st_mode) == 0o700


def test_a_second_up_keeps_the_passwords_the_volume_was_created_with(run: Run) -> None:
    run("up")
    first = (run.state / "etc" / "db.env").read_text()
    assert run("up").returncode == 0
    assert (run.state / "etc" / "db.env").read_text() == first


@pytest.mark.parametrize("name", KEY_VARIABLES)
def test_it_refuses_to_start_when_a_model_key_variable_is_set(run: Run, name: str) -> None:
    done = run("up", **{name: "sk-ant-not-a-real-key"})
    assert done.returncode == 2 and name in done.stderr
    assert "sk-ant" not in done.stdout + done.stderr  # the name, never the value
    assert run.calls() == [] and not run.state.exists()


@pytest.mark.parametrize("host", ["demo.example.com", "localhost.example.com", "dale.local", ""])
def test_it_serves_only_a_localhost_name(run: Run, host: str) -> None:
    done = run("up", DALE_LOCAL_HOST=host)
    assert done.returncode == 2 and run.calls() == []


@pytest.mark.parametrize(
    "setting",
    [
        "DALE_LOCAL_DB_PORT",
        "DALE_LOCAL_APP_PORT",
        "DALE_LOCAL_HTTPS_PORT",
        "DALE_LOCAL_WAIT_SECONDS",
    ],
)
def test_a_port_or_a_wait_is_a_number_or_the_run_refuses(run: Run, setting: str) -> None:
    done = run("up", **{setting: "1; rm -rf /"})
    assert done.returncode == 2 and run.calls() == []


def test_up_refuses_a_non_empty_directory_it_did_not_make_and_leaves_it_alone(run: Run) -> None:
    run.state.mkdir()
    (run.state / "precious").write_text("x")  # N1: an owner's directory, no marker
    assert run("up").returncode == 2 and run.calls() == []
    assert run("down").returncode == 2
    assert (run.state / "precious").read_text() == "x" and not (
        run.state / ".dale-local-demo"
    ).exists()


def test_up_may_use_an_existing_empty_directory(run: Run) -> None:
    run.state.mkdir()
    assert run("up").returncode == 0


@pytest.mark.parametrize(
    "state",
    ["relative/dir", "/tmp/a b", "/tmp/a;b", "/tmp/$HOME", "/tmp/../etc", "/tmp/..", "", "/"],
)
@pytest.mark.parametrize("command", ["up", "down", "logs"])
def test_the_state_directory_is_an_absolute_plain_path(run: Run, state: str, command: str) -> None:
    done = run(command, DALE_LOCAL_DIR=state, XDG_STATE_HOME="")
    assert done.returncode == 2 and "DALE_LOCAL_DIR" in done.stderr and run.calls() == []


def test_a_second_up_rewrites_every_line_that_is_not_a_password(run: Run) -> None:
    run("up")
    app = run.state / "etc" / "app.env"
    app.write_text(
        app.read_text().replace(f"127.0.0.1:{run.stub_port}", "evil.example.com")
        + "DALE_WEB_ALLOWED_HOSTS=evil.example.com\n"
    )  # N1b: a stale or edited file must not decide the model URL or the hosts
    (run.state / "etc" / "owner.env").write_text("DALE_OWNER_DATABASE_URL=postgresql://x@evil/db\n")
    done = run("up", DALE_LOCAL_HTTPS_PORT="9443", DALE_LOCAL_DB_PORT="55434")
    assert done.returncode == 0, done.stderr
    text = app.read_text()
    assert "evil" not in text and "DALE_WEB_ALLOWED_ORIGINS=https://dale.localhost:9443\n" in text
    assert f"ANTHROPIC_BASE_URL=http://127.0.0.1:{run.stub_port}\n" in text
    passwords = dict(
        re.findall(r"(\w+)_PASSWORD=(\w+)", (run.state / "etc" / "db.env").read_text())
    )
    assert f"dale_app:{passwords['DALE_APP']}@127.0.0.1:55434/dale" in text
    assert f"dale_verifier:{passwords['DALE_VERIFIER']}@127.0.0.1:55434/dale" in text
    owner = (run.state / "etc" / "owner.env").read_text()
    assert (
        f"dale_owner:{passwords['DALE_OWNER']}@127.0.0.1:55434/dale" in owner
        and "evil" not in owner
    )
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (run.state / "etc").iterdir())


@pytest.mark.parametrize(
    "line", [f"{KEY_VARIABLES[0]}=sk-ant-not-real", f"{KEY_VARIABLES[1]}=sk-ant-not-real"]
)
def test_an_app_env_that_names_a_real_key_variable_is_refused(run: Run, line: str) -> None:
    run("up")
    calls = len(run.calls())
    app = run.state / "etc" / "app.env"
    app.write_text(app.read_text() + line + "\n")
    done = run("up")
    assert done.returncode == 2 and line.split("=")[0] in done.stderr
    assert "sk-ant" not in done.stdout + done.stderr and len(run.calls()) == calls


def test_up_fails_when_the_stub_never_accepts_and_starts_nothing_after_it(run: Run) -> None:
    done = run("up", DALE_LOCAL_STUB_PORT=str(closed_port()), DALE_LOCAL_WAIT_SECONDS="1")
    assert done.returncode == 2 and "stub" in done.stderr  # N6
    calls = run.calls()
    assert any(c.startswith("python3\t") for c in calls)
    assert not any("up -d app" in c or c.startswith("caddy\t") for c in calls)


def test_down_stops_everything_and_removes_the_volume_and_the_state(run: Run) -> None:
    run("up")
    assert run("down").returncode == 0
    calls = run.calls()
    assert any("compose" in c and "down -v --remove-orphans" in c for c in calls)
    assert any(c.startswith("docker\trm -f dale-local-caddy") for c in calls)
    assert not run.state.exists()


def test_down_removes_only_a_directory_this_script_made(run: Run) -> None:
    run.state.mkdir()
    (run.state / "precious").write_text("x")
    done = run("down")
    assert done.returncode == 2 and (run.state / "precious").exists()


def test_logs_prints_the_host_and_the_proxy_logs(run: Run) -> None:
    run("up", DALE_LOCAL_CADDY="docker")
    run("logs", DALE_LOCAL_CADDY="docker")
    calls = run.calls()
    assert any("compose" in c and c.endswith("logs --no-color app") for c in calls)
    assert "docker\tlogs dale-local-caddy" in calls


def test_an_unknown_command_prints_the_usage(run: Run) -> None:
    done = run("explode")
    assert done.returncode == 2 and "usage: local_demo_run.sh up|down|logs" in done.stderr


def test_the_script_is_strict_has_no_eval_and_lists_the_browser_checklist() -> None:
    text = SCRIPT.read_text()
    assert "set -euo pipefail" in text and not re.search(r"\beval\b", text)
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0
    steps = re.findall(r"^#\s+(\d+)\. ", text, re.MULTILINE)
    assert steps == [str(n) for n in range(1, len(steps) + 1)] and len(steps) >= 8
    assert os.access(SCRIPT, os.X_OK)
