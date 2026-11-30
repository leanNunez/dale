"""`deploy/server/dale-deploy.sh` (slice 16a; design §9; G8 S8.1 server half, S8.3, S8.5; log
D172-D177): the server half of an owner-run deploy. Stub `docker` and `curl` first on `PATH` log
their argv (and `docker` the `DALE_IMAGE` and, beside the log, the settings it was given); nothing
is pulled, started or reached. As a user, not root, the script honors `PATH` (log D177)."""

import fcntl
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "server" / "dale-deploy.sh"
REPOSITORY = "ghcr.io/leannunez/dale"
NEW, OLD = "sha256:" + "a" * 64, "sha256:" + "b" * 64
DOCKER = """#!/bin/sh
printf 'docker\\t%s\\t%s\\n' "${DALE_IMAGE-}" "$*" >> "$STUB_LOG"
env | grep -E '^(DOCKER|COMPOSE)_|^LC_ALL=' >> "$STUB_LOG.env" || true
case "$*" in *"${STUB_FAILS:-@none@}"*) exit 2 ;; esac
case "$*" in
  version*) echo "${STUB_DOCKER_VERSION-29.1.0}" ;;
  *" ps -q app") printf '%s' "${STUB_RUNNING_APP-}" ;;
  "image inspect"*) printf '%s\\n' "$STUB_REPO_DIGESTS" ;;
  *" run -T --rm migrate") exit "${STUB_MIGRATE_EXIT:-0}" ;;
  *"dale.apps.demo pause"*) echo "${STUB_PAUSE_SAID-pause: done; paused (deploy) since now}"
    exit "${STUB_PAUSE_EXIT:-0}" ;;
  *"dale.apps.demo resume"*) exit "${STUB_RESUME_EXIT:-0}" ;;
esac
"""
CURL = """#!/bin/sh
printf 'curl\\t\\t%s\\n' "$*" >> "$STUB_LOG"
exit "${STUB_CURL_EXIT:-0}"
"""


class Deploy:
    def __init__(self, tmp_path: Path) -> None:
        self.root, self.log, self.bin = tmp_path / "opt", tmp_path / "argv.log", tmp_path / "bin"
        self.state = self.root / "state"
        self.bin.mkdir()
        for directory in (self.root, self.root / "deploy", self.root / "db"):
            directory.mkdir(0o755)  # writable by no other user under any umask
        (self.root / "deploy" / "compose.yml").touch(0o644)
        for name, body in (("docker", DOCKER), ("curl", CURL)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
            "DALE_DEPLOY_ROOT": str(self.root),
            "DALE_DEPLOY_WAIT_SECONDS": "2",
            "STUB_REPO_DIGESTS": f"{REPOSITORY}@{NEW}",
        }

    def __call__(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def calls(self) -> list[list[str]]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [line.split("\t") for line in lines]

    def record(self, name: str) -> str | None:
        path = self.state / name
        return path.read_text() if path.exists() else None

    def deployed(self, version: str, digest: str) -> None:
        self.state.mkdir(parents=True, mode=0o700)
        (self.state / "current").write_text(f"{version} {digest}\n")


@pytest.fixture
def deploy(tmp_path: Path) -> Deploy:
    return Deploy(tmp_path)


def called(deploy: Deploy, *words: str) -> list[int]:
    """The positions of the logged calls whose argv holds every word."""
    return [i for i, (_, _, argv) in enumerate(deploy.calls()) if all(w in argv for w in words)]


@pytest.mark.parametrize(
    "args",
    [
        ["v0.3;rm -rf /", NEW], ["v0.3\n", NEW], ["v0.3\nv0.4", NEW], ["xv0.3", NEW],
        ["v0.3x", NEW], ["0.3", NEW], ["v0", NEW], ["v0.3.1.2", NEW], ["$(id)", NEW],
        ["v0.3", NEW + "\n"], ["v0.3", NEW + "\nrm -rf /"], ["v0.3", "x" + NEW],
        ["v0.3", NEW + "0"], ["v0.3", NEW[:-1]], ["v0.3", "sha256:" + "A" * 64], ["v0.3", "a" * 64],
        ["v0.3"], ["v0.3", NEW, "extra"], [],
    ],
)  # fmt: skip
def test_every_argument_is_checked_before_any_docker_call(deploy: Deploy, args: list[str]) -> None:
    done = deploy(*args)
    assert done.returncode == 2
    assert deploy.calls() == [] and not deploy.state.exists()
    assert "rm -rf" not in done.stderr and "$(id)" not in done.stderr  # the value is not echoed


def test_a_bad_wait_setting_is_refused_before_any_docker_call(deploy: Deploy) -> None:
    done = deploy("v0.3", NEW, DALE_DEPLOY_WAIT_SECONDS="a[$(touch x)]")
    assert done.returncode == 2 and deploy.calls() == []


def test_a_first_deploy_takes_no_pause_and_leaves_the_demo_paused_initial(deploy: Deploy) -> None:
    done = deploy("v0.3", NEW)
    assert done.returncode == 0, done.stderr
    assert called(deploy, "dale.apps.demo") == []  # neither a pause nor a resume
    order = [
        called(deploy, "pull", f"{REPOSITORY}@{NEW}")[0],
        called(deploy, "pull", f"{REPOSITORY}:v0.3")[0],
        called(deploy, "up -d --wait db")[0],
        called(deploy, "--profile ops run -T --rm migrate")[0],
        called(deploy, "up -d app")[0],
        called(deploy, "/health")[0],
    ]
    assert order == sorted(order)
    assert deploy.record("current") == f"v0.3 {NEW}\n" and deploy.record("previous") is None
    assert "paused (initial)" in done.stdout


def test_a_deploy_pauses_with_the_old_image_and_runs_the_new_one(deploy: Deploy) -> None:
    deploy.deployed("v0.2", OLD)
    done = deploy("v0.3.1", NEW, STUB_REPO_DIGESTS=f"{REPOSITORY}@{OLD}\n{REPOSITORY}@{NEW}")
    assert done.returncode == 0, done.stderr
    calls = deploy.calls()
    [pause] = called(
        deploy, "run -T --rm --no-deps app python -m dale.apps.demo pause --reason deploy"
    )
    [migrate] = called(deploy, "--profile ops run -T --rm migrate")
    [start] = called(deploy, "up -d app")
    assert pause < migrate < start < called(deploy, "/health")[0]
    assert calls[pause][1] == f"{REPOSITORY}@{OLD}"
    assert calls[migrate][1] == calls[start][1] == f"{REPOSITORY}@{NEW}"
    compose = [call for call in calls if call[2].startswith("compose ")]
    assert compose and all(image.startswith(f"{REPOSITORY}@sha256:") for _, image, _ in compose)
    assert (
        called(deploy, "dale.apps.demo resume") == []
    )  # the owner's script resumes after its smoke (16b)
    assert deploy.record("current") == f"v0.3.1 {NEW}\n"
    assert deploy.record("previous") == f"v0.2 {OLD}\n"  # the runbook's manual rollback
    assert stat.S_IMODE(deploy.state.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in deploy.state.iterdir()} == {0o600}


def test_a_redeploy_of_the_running_version_keeps_the_previous_record(deploy: Deploy) -> None:
    deploy.deployed("v0.2", OLD)
    deploy("v0.3", NEW)
    assert deploy("v0.3", NEW).returncode == 0
    assert (deploy.record("current"), deploy.record("previous")) == (
        f"v0.3 {NEW}\n",
        f"v0.2 {OLD}\n",
    )


@pytest.mark.parametrize(
    "digests",
    ["", f"{REPOSITORY}@{OLD}", f"ghcr.io/other/dale@{NEW}", f"{REPOSITORY}@{NEW}x",
     f"x{REPOSITORY}@{NEW}"],
)  # fmt: skip
def test_a_version_that_names_another_digest_starts_nothing(
    deploy: Deploy, digests: str
) -> None:  # S8.5
    deploy.deployed("v0.2", OLD)
    done = deploy("v0.3", NEW, STUB_REPO_DIGESTS=digests)
    assert done.returncode == 1
    assert [argv.split()[0] for _, _, argv in deploy.calls()] == [
        "version",
        "pull",
        "pull",
        "image",
    ]
    assert deploy.record("current") == f"v0.2 {OLD}\n" and deploy.record("previous") is None


def test_a_failed_migration_resumes_the_deploy_pause_and_keeps_the_old_image(
    deploy: Deploy,
) -> None:  # S8.3
    deploy.deployed("v0.2", OLD)
    done = deploy("v0.3", NEW, STUB_MIGRATE_EXIT="1")
    assert done.returncode == 1
    calls = deploy.calls()
    [resume] = called(deploy, "python -m dale.apps.demo resume --if-reason deploy")
    assert called(deploy, "--profile ops run -T --rm migrate")[0] < resume
    assert calls[resume][1] == f"{REPOSITORY}@{OLD}"
    assert called(deploy, "up -d app") == [] and called(deploy, "/health") == []
    assert deploy.record("current") == f"v0.2 {OLD}\n" and deploy.record("previous") is None
    assert "migration failed" in done.stderr


@pytest.mark.parametrize(
    "said", ["pause: no change; paused (deploy) since then", "pause: no change; paused (operator)"]
)
def test_a_failed_migration_resumes_no_pause_this_run_did_not_take(
    deploy: Deploy, said: str
) -> None:  # log D174: a rollback over a failed smoke must not open the failed version
    deploy.deployed("v0.3", NEW)
    rollback = {"STUB_REPO_DIGESTS": f"{REPOSITORY}@{OLD}", "STUB_PAUSE_SAID": said}
    done = deploy("v0.2", OLD, STUB_MIGRATE_EXIT="1", **rollback)
    assert done.returncode == 1 and called(deploy, "dale.apps.demo resume") == []
    assert "stays paused" in done.stderr


def test_a_failed_first_migration_resumes_nothing(deploy: Deploy) -> None:
    done = deploy("v0.3", NEW, STUB_MIGRATE_EXIT="1")
    assert done.returncode == 1
    assert called(deploy, "dale.apps.demo") == [] and called(deploy, "up -d app") == []
    assert deploy.record("current") is None


def test_a_failed_pause_changes_nothing(deploy: Deploy) -> None:
    deploy.deployed("v0.2", OLD)
    assert deploy("v0.3", NEW, STUB_PAUSE_EXIT="1").returncode == 1
    assert called(deploy, "migrate") == [] and called(deploy, "up -d app") == []
    assert deploy.record("current") == f"v0.2 {OLD}\n"


def test_the_health_check_is_one_read_only_local_request_with_host_and_client(
    deploy: Deploy,
) -> None:  # the demo host refuses a request without `X-Forwarded-For`
    deploy("v0.3", NEW)
    [(_, _, argv)] = [call for call in deploy.calls() if call[0] == "curl"]
    assert argv.endswith(" http://127.0.0.1:8000/health")
    assert "-H Host: 127.0.0.1:8000" in argv and "-H X-Forwarded-For: 127.0.0.1" in argv
    assert not any(flag in argv.split() for flag in ("-X", "-d", "--data", "--request", "-T"))


def test_a_failing_health_check_exits_1_with_the_records_set_for_a_rollback(
    deploy: Deploy,
) -> None:
    deploy.deployed("v0.2", OLD)
    done = deploy("v0.3", NEW, STUB_CURL_EXIT="7")
    assert done.returncode == 1
    assert len(called(deploy, "/health")) == 2  # one try a second, up to the wait setting
    assert called(deploy, "dale.apps.demo resume") == []  # the demo stays paused (deploy)
    assert (deploy.record("current"), deploy.record("previous")) == (
        f"v0.3 {NEW}\n",
        f"v0.2 {OLD}\n",
    )
    assert f"v0.2 {OLD}" in done.stderr  # the rollback the runbook names


def test_docker_28_is_enough(deploy: Deploy) -> None:
    assert deploy("v0.3", NEW, STUB_DOCKER_VERSION="28.0.0").returncode == 0


@pytest.mark.parametrize("version", ["27.5.1", "9.0.0", "", "unknown"])
def test_docker_before_28_is_refused_before_anything_else(deploy: Deploy, version: str) -> None:
    done = deploy("v0.3", NEW, STUB_DOCKER_VERSION=version)  # log D175
    assert done.returncode == 1 and "28" in done.stderr
    assert [argv for _, _, argv in deploy.calls()] == ["version --format {{.Server.Version}}"]


@pytest.mark.parametrize(
    "record", [f"v0.2 {OLD}\nrm -rf /\n", f"v0.2;x {OLD}\n", f"v0.2 {OLD[:-1]}\n", ""]
)
def test_a_malformed_current_record_stops_before_any_docker_call(
    deploy: Deploy, record: str
) -> None:
    deploy.state.mkdir(parents=True, mode=0o700)
    (deploy.state / "current").write_text(record)
    assert deploy("v0.3", NEW).returncode == 1 and deploy.calls() == []


def test_a_state_directory_open_to_others_is_refused(deploy: Deploy) -> None:
    deploy.state.mkdir(parents=True, mode=0o700)
    deploy.state.chmod(0o755)
    assert deploy("v0.3", NEW).returncode == 1 and deploy.calls() == []


def test_a_second_deploy_at_once_is_refused(deploy: Deploy) -> None:
    deploy.state.mkdir(parents=True, mode=0o700)
    with (deploy.state / ".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = deploy("v0.3", NEW)
    assert done.returncode == 1 and deploy.calls() == []


def test_docker_and_compose_see_none_of_the_callers_settings(deploy: Deploy) -> None:  # D177
    inherited = {name: "x" for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
                 "COMPOSE_FILE", "COMPOSE_PROFILES", "COMPOSE_PROJECT_NAME")}  # fmt: skip
    assert deploy("v0.3", NEW, LC_ALL="C.UTF-8", **inherited).returncode == 0
    assert set(Path(f"{deploy.log}.env").read_text().splitlines()) == {"LC_ALL=C"}


def test_as_root_the_path_the_root_and_the_wait_are_fixed(deploy: Deploy) -> None:  # log D177
    (deploy.bin / "find").write_text('#!/bin/sh\nprintf "find\\t\\t%s\\n" "$*" >> "$STUB_LOG"\n')
    (deploy.bin / "find").chmod(0o755)  # a stub that would pass every check, were it run
    done = deploy("v0.3", NEW, DALE_DEPLOY_AS_ROOT="1", DALE_DEPLOY_WAIT_SECONDS="x")
    assert done.returncode == 1 and "/opt/dale must be" in done.stderr  # not the wait's exit 2
    assert deploy.calls() == []


@pytest.mark.parametrize(
    ("path", "kind"),
    [(path, bit) for path in ("", "deploy", "deploy/compose.yml", "deploy/.env", "db")
     for bit in (0o020, 0o002)]
    + [("deploy/compose.yml", "link"), ("deploy/.env", "link"), ("deploy/.env", "dangling"),
       ("db", "link"), ("deploy/compose.yml", "missing"), ("deploy/compose.yml", "directory"),
       ("db", "file"), ("state", "file"), ("/usr", "")],
)  # fmt: skip
def test_a_root_entry_another_user_can_change_is_refused(
    deploy: Deploy, path: str, kind: int | str
) -> None:  # log D177: Compose runs what these name as root; `/usr` is root's
    target, real = deploy.root / path, deploy.root / "real"
    if isinstance(kind, int):
        target.touch()
        target.chmod(stat.S_IMODE(target.stat().st_mode) | kind)
    elif kind:
        target.rename(real) if target.exists() else real.touch()
        actions: dict[str, Callable[[], object]] = {
            "link": lambda: target.symlink_to(real), "missing": lambda: None,
            "dangling": lambda: target.symlink_to(deploy.root / "none"),
            "directory": target.mkdir, "file": lambda: target.touch(0o600),
        }  # fmt: skip
        actions[kind]()
    done = deploy("v0.3", NEW, **({"DALE_DEPLOY_ROOT": path} if path == "/usr" else {}))
    assert done.returncode == 1 and f"{target} must be" in done.stderr and deploy.calls() == []


def test_a_wait_setting_with_a_leading_zero_reads_as_base_10(deploy: Deploy) -> None:  # D177
    done = deploy("v0.3", NEW, DALE_DEPLOY_WAIT_SECONDS="08")
    assert done.returncode == 0 and len(called(deploy, "/health")) == 1, done.stderr


@pytest.mark.parametrize(
    "step", ["ps -q app", f"pull --quiet {REPOSITORY}@", f"pull --quiet {REPOSITORY}:",
             "image inspect", "up -d --wait db", "up -d app"],
)  # fmt: skip
def test_a_failed_docker_call_exits_1(deploy: Deploy, step: str) -> None:  # log D177
    if step != "ps -q app":  # only a first deploy looks for a running app
        deploy.deployed("v0.2", OLD)
    done = deploy("v0.3", NEW, STUB_FAILS=step)  # the stub exits 2, the code of bad arguments
    assert done.returncode == 1 and called(deploy, "/health") == []
    started = f"Roll back by the runbook to: v0.2 {OLD}" in done.stderr  # the demo stays paused
    assert started == (step == "up -d app") == bool(called(deploy, "migrate"))


def test_a_running_app_without_a_current_record_is_refused(deploy: Deploy) -> None:  # log D177
    done = deploy("v0.3", NEW, STUB_RUNNING_APP="3f2a9c\n")  # the state directory was lost
    assert done.returncode == 1 and "current" in done.stderr and deploy.record("current") is None
    assert [argv.split()[0] for _, _, argv in deploy.calls()] == ["version", "compose"]


@pytest.mark.parametrize("status", [0, 3, 5])
def test_resume_lifts_the_deploy_pause_with_the_current_image_and_passes_its_status(
    deploy: Deploy, status: int
) -> None:  # the owner's deploy.sh, after a passing smoke (16b, log D178)
    deploy.deployed("v0.3", NEW)
    done = deploy("resume", "v0.3", NEW, STUB_RESUME_EXIT=str(status))
    assert done.returncode == status
    [(_, _, health), (_, image, argv)] = deploy.calls()  # no pull, pause, migration or start
    assert "http://127.0.0.1:8000/health" in health and image == f"{REPOSITORY}@{NEW}"
    assert argv.endswith(
        "run -T --rm --no-deps app python -m dale.apps.demo resume --if-reason deploy"
    )


def test_resume_of_a_version_that_does_not_answer_health_resumes_nothing(deploy: Deploy) -> None:
    deploy.deployed("v0.3", NEW)  # a manual resume after a failed start or check (log D183)
    done = deploy("resume", "v0.3", NEW, STUB_CURL_EXIT="7")
    assert done.returncode == 1 and called(deploy, "dale.apps.demo") == []
    assert "nothing resumed" in done.stderr


def test_resume_while_a_deploy_runs_is_refused(deploy: Deploy) -> None:
    deploy.deployed("v0.3", NEW)
    with (deploy.state / ".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = deploy("resume", "v0.3", NEW)
    assert done.returncode == 1 and deploy.calls() == []


@pytest.mark.parametrize("current", [None, f"v0.2 {NEW}", f"v0.3 {OLD}"])
def test_resume_refuses_a_version_that_is_not_the_current_record(
    deploy: Deploy, current: str | None
) -> None:
    if current is not None:
        deploy.deployed(*current.split())
    done = deploy("resume", "v0.3", NEW)
    assert done.returncode == 1 and deploy.calls() == [] and "nothing resumed" in done.stderr


@pytest.mark.parametrize(
    "args",
    [["resume", "v0.3"], ["resume", "v0.3;id", NEW], ["resume", "v0.3", NEW + "\n"],
     ["resume", "v0.3", NEW, "x"], ["Resume", "v0.3", NEW], ["v0.3", NEW, "resume"]],
)  # fmt: skip
def test_resume_checks_every_argument_first(deploy: Deploy, args: list[str]) -> None:
    deploy.deployed("v0.3", NEW)
    done = deploy(*args)
    assert done.returncode == 2 and deploy.calls() == []
