"""`deploy/deploy.sh` (slices H4 and H4b; design §9; G8 S8.1, S8.3, S8.5; log D198, D202, D211) and
`deploy/smoke.sh` (slice 16b; G9 S9.1-S9.3, G6 S6.3 public side; log D179-D183): the owner's half
of a deploy. Stub `gh`, `docker`, `ssh`, `curl` and `nc` first on `PATH` log their argv one field a
tab; nothing reaches a network, a registry, Render or a key. `curl` answers each smoke URL with a
canned response (status line, headers, body) and keeps what a `--config -` call reads on stdin."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY, SMOKE = ROOT / "deploy" / "deploy.sh", ROOT / "deploy" / "smoke.sh"
BASH = shutil.which("bash") or "/bin/bash"
DOMAIN = "demo.example.com"
DIGEST, OTHER = "sha256:" + "a" * 64, "sha256:" + "b" * 64
IMAGE = f"ghcr.io/leannunez/dale@{DIGEST}"
ENCODED = "ghcr.io%2Fleannunez%2Fdale%40sha256%3A" + "a" * 64
KEY = "S3cretK3y_value-1"
HOOK = f"https://api.render.com/deploy/srv-d1example0000000000?key={KEY}"
LOG = (
    '(printf %s "$(basename "$0")"; printf "\\t%s" "$@"; echo) >> "$STUB_LOG"\n'
    '[ -z "${DALE_RENDER_DEPLOY_HOOK+x}${hook+x}" ] || basename "$0" >> "$STUB_LOG.leak"\n'
)
STUBS = {
    "gh": f'#!/bin/sh\n{LOG}printf "%s\\n" "$STUB_BODY"\nexit "${{STUB_GH_EXIT:-0}}"\n',
    "ssh": f"#!/bin/sh\n{LOG}exit 255\n",
    "docker": f"""#!/bin/sh
{LOG}case "$*" in
  pull*) exit "${{STUB_PULL_EXIT:-0}}" ;;
  "image inspect"*) printf '%s\\n' "$STUB_REPO_DIGESTS" ;;
  *" pause "*) echo "$STUB_PAUSE_SAID"; exit "${{STUB_PAUSE_EXIT:-0}}" ;;
  *" alembic "*) exit "${{STUB_MIGRATE_EXIT:-0}}" ;;
  *" resume "*) echo "resume: done; running"; exit "${{STUB_RESUME_EXIT:-0}}" ;;
esac
""",
    "curl": f"""#!/bin/sh
{LOG}case "$*" in
  *--config*) cat >> "$STUB_LOG.config"; printf '%s' "${{STUB_HOOK_CODE-200}}"
    exit "${{STUB_HOOK_EXIT:-0}}" ;;
  *http://*) printf '%s' "$STUB_HTTP" ;;
  */v1/conversations*) printf '%s' "$STUB_CREATE" ;;
  */health*) printf '%s' "$STUB_HEALTH" ;;
  *) printf '%s' "$STUB_PAGE" ;;
esac
exit "${{STUB_CURL_EXIT:-0}}"
""",
    "nc": f"""#!/bin/sh
{LOG}[ -z "${{STUB_NC_DEAD-}}" ] || exit 1
case " $* " in *" 443 "* | *" ${{STUB_OPEN_PORT:-none}} "*) exit 0 ;; esac
exit 1
""",
}
HSTS = ("Strict-Transport-Security", "max-age=31536000")
CSP = ("Content-Security-Policy", "default-src 'self'; script-src 'self'")
REFUSED = '{"conversation_id":null,"seq":0,"error":{"code":"notice_not_accepted","message":"x"}}'


def answer(status: str, *headers: tuple[str, str], body: str = "") -> str:
    """A response as `curl -i` prints it, with CRLF line ends."""
    lines = [status, *(f"{name}: {value}" for name, value in headers)]
    return "\r\n".join(lines) + "\r\n\r\n" + body


ANSWERS = {
    "STUB_HEALTH": answer("HTTP/2 200", ("content-type", "application/json"), HSTS, body="{}"),
    "STUB_PAGE": answer("HTTP/2 200", HSTS, CSP, body="<!doctype html>"),
    "STUB_HTTP": answer(
        "HTTP/1.1 308 Permanent Redirect", ("Location", f"https://{DOMAIN}/health")
    ),
    "STUB_CREATE": answer("HTTP/2 403", ("strict-transport-security", "max-age=1"), body=REFUSED),
}


class Owner:
    def __init__(self, tmp_path: Path) -> None:
        self.log, self.bin = tmp_path / "argv.log", tmp_path / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.env_file = tmp_path / "owner.env"  # outside the repository, mode 600
        self.env_file.write_text("DALE_OWNER_DATABASE_URL=x\nDALE_APP_DATABASE_URL=y\n")
        self.env_file.chmod(0o600)
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
            "STUB_BODY": f"Image: {IMAGE}",
            "STUB_REPO_DIGESTS": IMAGE,
            "STUB_PAUSE_SAID": "pause: done; paused (deploy) since now",
            "DALE_DOMAIN": DOMAIN,
            "DALE_RENDER_DEPLOY_HOOK": HOOK,
            "DALE_OWNER_ENV_FILE": str(self.env_file),
            **ANSWERS,
        }

    def run(self, script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.bash([str(script), *args], env)

    def bash(self, argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, *argv],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def deploy(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(DEPLOY, *args, **env)

    def config(self) -> str:  # what curl read on stdin
        read = self.log.with_name(self.log.name + ".config")
        return read.read_text() if read.exists() else ""

    def smoke(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(SMOKE, *args, **env)

    def calls(self, program: str | None = None) -> list[list[str]]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        calls = [line.split("\t") for line in lines]
        return [c for c in calls if program is None or c[0] == program]


@pytest.fixture
def owner(tmp_path: Path) -> Owner:
    return Owner(tmp_path)


# H4.1: the owner's deploy script on Render (log D198, D202, D211).


def docker_run(*command: str, env_file: str) -> list[str]:
    return ["docker", "run", "--rm", "--pull", "never", "--env-file", env_file, IMAGE, *command]


def pause(env_file: str) -> list[str]:
    return docker_run("python", "-m", "dale.apps.demo", "pause", "--reason", "deploy",
                      env_file=env_file)  # fmt: skip


def migrate(env_file: str) -> list[str]:
    return docker_run("alembic", "upgrade", "head", env_file=env_file)


def resume(env_file: str) -> list[str]:
    return docker_run("python", "-m", "dale.apps.demo", "resume", "--if-reason", "deploy",
                      env_file=env_file)  # fmt: skip


PULLS = [
    ["docker", "pull", "--quiet", IMAGE],
    ["docker", "pull", "--quiet", "ghcr.io/leannunez/dale:v0.3"],
    ["docker", "image", "inspect", "--format", "{{range .RepoDigests}}{{println .}}{{end}}",
     "ghcr.io/leannunez/dale:v0.3"],
]  # fmt: skip


@pytest.mark.parametrize(
    "args",
    [["v0.3;rm -rf /"], ["v0.3\n"], ["$(id)"], ["xv0.3"], ["v0.3x"], ["0.3"], ["v0"],
     ["v0.3.1.2"], ["-v0.3"], [""], [], ["v0.3", "v0.4"], ["--first"], ["v0.3", "--first"],
     ["--first", "--first", "v0.3"], ["--frist", "v0.3"], ["finish"], ["finish", "--first"],
     ["finish", "finish", "v0.3"], ["--first", "finish", "v0.3"], ["finish", "v0.3", "--first"],
     ["finish", "--first", "--first", "v0.3"], ["Finish", "v0.3"], ["finish", "v0.3;id"]],
)  # fmt: skip
def test_a_bad_version_is_refused_before_gh_or_docker(owner: Owner, args: list[str]) -> None:
    done = owner.deploy(*args)
    assert done.returncode == 2 and owner.calls() == []
    assert "rm -rf" not in done.stderr and "$(id)" not in done.stderr


@pytest.mark.parametrize("domain", ["", "Demo.example.com", "demo", "-x.example.com", "a b.com"])
@pytest.mark.parametrize("first", [[], ["--first"]])
def test_a_bad_domain_is_refused_before_gh_or_docker(
    owner: Owner, domain: str, first: list[str]
) -> None:  # with --first, an empty domain is refused when a hook is set
    done = owner.deploy(*first, "v0.3", DALE_DOMAIN=domain)
    assert done.returncode == 2 and owner.calls() == []


@pytest.mark.parametrize(
    "hook",
    ["", "http://api.render.com/deploy/srv-abc?key=k", "https://api.render.com/deploy/abc?key=k",
     "https://api.render.com.evil.example/deploy/srv-abc?key=k", "https://api.render.com/deploy/srv-abc",
     "https://evil.example/?u=https://api.render.com/deploy/srv-abc?key=k",
     "https://api.render.com/deploy/srv-abc?key=", "https://api.render.com/deploy/srv-abc?key=k&x=1",
     "https://api.render.com/deploy/srv-abc?key=k\n", 'https://api.render.com/deploy/srv-abc?key=k"',
     "https://api.render.com/deploy/srv-ABC?key=k", "https://api.render.com/deploy/srv-abc?key=k x",
     "https://api.render.com:8443/deploy/srv-abc?key=k", " " + HOOK],
)  # fmt: skip
def test_a_bad_deploy_hook_is_refused_before_gh_or_docker(owner: Owner, hook: str) -> None:
    done = owner.deploy("v0.3", DALE_RENDER_DEPLOY_HOOK=hook)
    assert done.returncode == 2 and owner.calls() == []
    assert "DALE_RENDER_DEPLOY_HOOK" in done.stderr and "key=" not in done.stdout + done.stderr


def test_a_first_deploy_needs_both_or_neither_of_the_hook_and_the_domain(owner: Owner) -> None:
    assert owner.deploy("--first", "v0.3", DALE_DOMAIN="").returncode == 2
    assert owner.calls() == []
    assert (
        owner.deploy("--first", "v0.3", DALE_DOMAIN="", DALE_RENDER_DEPLOY_HOOK="").returncode == 0
    )


def bad_env_files(tmp_path: Path) -> list[str]:
    directory, link = tmp_path / "dir", tmp_path / "link.env"
    directory.mkdir(mode=0o700)
    link.symlink_to(tmp_path / "owner.env")
    shared = []
    for mode in (0o640, 0o604, 0o601):
        path = tmp_path / f"mode{mode:o}.env"
        path.write_text("X=1\n")
        path.chmod(mode)
        shared.append(str(path))
    relative = os.path.relpath(tmp_path / "owner.env")  # from the working directory: it exists
    return ["", relative, "./owner.env", str(tmp_path / "missing.env"), str(directory),
            str(link), f"{tmp_path}/owner.env\n", *shared]  # fmt: skip


@pytest.mark.parametrize("index", range(10))
def test_a_bad_owner_env_file_is_refused_before_gh_or_docker(
    owner: Owner, tmp_path: Path, index: int
) -> None:  # unset, relative, missing, a directory, a link, readable or runnable by others
    done = owner.deploy("v0.3", DALE_OWNER_ENV_FILE=bad_env_files(tmp_path)[index])
    assert done.returncode == 2 and owner.calls() == []
    assert "DALE_OWNER_ENV_FILE" in done.stderr


def test_an_owner_env_file_inside_the_repository_is_refused(owner: Owner, tmp_path: Path) -> None:
    (tmp_path / "repo" / "deploy").mkdir(parents=True)  # a copy of the script in its own tree
    script = Path(shutil.copy(DEPLOY, tmp_path / "repo" / "deploy" / "deploy.sh"))
    inside = Path(shutil.copy(owner.env_file, tmp_path / "repo" / "deploy" / "owner.env"))
    inside.chmod(0o600)
    assert owner.run(script, "v0.3", DALE_OWNER_ENV_FILE=str(inside)).returncode == 2
    assert owner.calls() == []
    assert owner.run(script, "v0.3").returncode == 0  # the same copy, the file outside its tree


def test_the_digest_is_read_from_the_release_of_that_version(owner: Owner) -> None:
    assert owner.deploy("v0.3.1").returncode == 0
    assert owner.calls("gh") == [
        ["gh", "release", "view", "v0.3.1", "--repo", "leanNunez/dale", "--json", "body",
         "--jq", ".body"],
    ]  # fmt: skip


@pytest.mark.parametrize(
    "body",
    ["", "Image: ghcr.io/leannunez/dale", f"{DIGEST}\n{OTHER}", f"{DIGEST} {DIGEST}",
     f"{DIGEST}\nsha256:", f"x@{DIGEST}0", f"x@{DIGEST[:-1]}", "sha256:" + "A" * 64],
)  # fmt: skip
def test_a_release_body_without_exactly_one_digest_is_refused(owner: Owner, body: str) -> None:
    done = owner.deploy("v0.3", STUB_BODY=body)  # log D182
    assert done.returncode == 1 and owner.calls("docker") == [] and "sha256" in done.stderr


def test_an_unreadable_release_deploys_nothing(owner: Owner) -> None:
    done = owner.deploy("v0.3", STUB_GH_EXIT="1")
    assert done.returncode == 1 and owner.calls("docker") == []


def test_a_deploy_pulls_checks_pauses_migrates_and_posts_the_hook_once(owner: Owner) -> None:
    done = owner.deploy("v0.3")
    assert done.returncode == 0, done.stderr
    env_file = str(owner.env_file)
    assert owner.calls("docker") == [*PULLS, pause(env_file), migrate(env_file)]
    assert [c[0] for c in owner.calls()] == ["gh", "docker", "docker", "docker", "docker",
                                             "docker", "curl"]  # fmt: skip
    assert "finish" in done.stdout and "pause: done" in done.stdout


def test_the_hook_url_reaches_curl_on_stdin_only_with_the_encoded_digest(owner: Owner) -> None:
    done = owner.deploy("v0.3")
    [curl] = owner.calls("curl")
    assert curl[1] == "-q" and curl[curl.index("--config") + 1] == "-"
    assert curl[curl.index("-X") + 1] == "POST" and "--noproxy" in curl
    assert not [field for field in curl if "render.com" in field or KEY in field]
    assert owner.config().splitlines() == [f'url = "{HOOK}&imgURL={ENCODED}"']
    assert KEY not in done.stdout + done.stderr


@pytest.mark.parametrize(
    "env",
    [{}, {"SHELLOPTS": "allexport"}, {"SHELLOPTS": "allexport:xtrace"}, {"hook": "inherited"}],
)  # an exported allexport, or an exported `hook` the script's own variable would keep
def test_the_hook_reaches_no_other_program_and_no_trace(owner: Owner, env: dict[str, str]) -> None:
    done = owner.bash(["-x", str(DEPLOY), "v0.3"], env)  # bash -x: the script turns tracing off
    assert done.returncode == 0, done.stderr
    assert KEY not in done.stdout + done.stderr
    assert not owner.log.with_name(owner.log.name + ".leak").exists()  # no child's environment


@pytest.mark.parametrize(
    "digests", ["", f"ghcr.io/leannunez/dale@{OTHER}", f"ghcr.io/leannunez/dale@{DIGEST}0",
                f"other.io/leannunez/dale@{DIGEST}", "ghcr.io/leannunez/dale:v0.3"],
)  # fmt: skip
def test_a_version_tag_not_naming_the_digest_pauses_nothing(owner: Owner, digests: str) -> None:
    done = owner.deploy("v0.3", STUB_REPO_DIGESTS=digests)  # S8.5
    assert done.returncode == 1 and owner.calls("docker") == PULLS and owner.calls("curl") == []
    assert "S8.5" in done.stderr


@pytest.mark.parametrize("failing", [{"STUB_PULL_EXIT": "1"}, {"STUB_PAUSE_EXIT": "1"}])
def test_a_failed_pull_or_pause_migrates_nothing(owner: Owner, failing: dict[str, str]) -> None:
    done = owner.deploy("v0.3", **failing)
    assert done.returncode == 1 and owner.calls("curl") == []
    assert migrate(str(owner.env_file)) not in owner.calls("docker")


@pytest.mark.parametrize("status", ["0", "5", "1"])
def test_a_failed_migration_resumes_its_pause_and_posts_no_hook(owner: Owner, status: str) -> None:
    done = owner.deploy("v0.3", STUB_MIGRATE_EXIT="1", STUB_RESUME_EXIT=status)  # S8.3
    env_file = str(owner.env_file)
    assert done.returncode == 1 and owner.calls("curl") == []
    assert owner.calls("docker") == [*PULLS, pause(env_file), migrate(env_file), resume(env_file)]
    assert "keeps serving" in done.stderr
    assert ("by hand" in done.stderr) == (status == "1")


def test_a_failed_migration_keeps_a_pause_this_run_did_not_take(owner: Owner) -> None:
    said = "pause: no change; paused (deploy) since then"  # a failed smoke's pause (log D174)
    done = owner.deploy("v0.3", STUB_MIGRATE_EXIT="1", STUB_PAUSE_SAID=said)
    assert done.returncode == 1 and resume(str(owner.env_file)) not in owner.calls("docker")


def test_a_first_deploy_skips_the_pause_and_starts_with_the_hook(owner: Owner) -> None:
    done = owner.deploy("--first", "v0.3")
    assert done.returncode == 0, done.stderr
    assert owner.calls("docker") == [*PULLS, migrate(str(owner.env_file))]
    assert len(owner.calls("curl")) == 1 and "finish --first" in done.stdout


def test_a_first_deploy_without_a_hook_prints_the_image_after_the_migration(owner: Owner) -> None:
    done = owner.deploy("--first", "v0.3", DALE_RENDER_DEPLOY_HOOK="", DALE_DOMAIN="")
    assert done.returncode == 0, done.stderr
    assert [c[0] for c in owner.calls()] == ["gh", "docker", "docker", "docker", "docker"]
    assert owner.calls("docker")[-1] == migrate(str(owner.env_file))
    assert IMAGE in done.stdout.splitlines()


def test_a_failed_first_migration_resumes_nothing(owner: Owner) -> None:
    done = owner.deploy("--first", "v0.3", STUB_MIGRATE_EXIT="1")
    assert done.returncode == 1 and owner.calls("docker") == [*PULLS, migrate(str(owner.env_file))]
    assert owner.calls("curl") == []


@pytest.mark.parametrize(
    "failing", [{"STUB_HOOK_EXIT": "7"}, {"STUB_HOOK_CODE": "404"}, {"STUB_HOOK_CODE": "500"},
                {"STUB_HOOK_CODE": ""}],
)  # fmt: skip
def test_a_failed_hook_exits_1_resumes_nothing_and_never_shows_the_hook(
    owner: Owner, failing: dict[str, str]
) -> None:  # Render may have started it: the owner looks at the dashboard first
    done = owner.deploy("v0.3", **failing)
    assert done.returncode == 1 and len(owner.calls("curl")) == 1
    assert resume(str(owner.env_file)) not in owner.calls("docker")
    assert KEY not in done.stdout + done.stderr and "dashboard" in done.stderr


def test_the_ssh_path_is_gone(owner: Owner) -> None:
    assert owner.deploy("v0.3").returncode == 0 and owner.calls("ssh") == []
    assert "dale-deploy" not in DEPLOY.read_text() and "ssh" not in DEPLOY.read_text()


# H4b.1: `finish`, the smoke and the resume once Render shows the deploy live (log D211, D222).

SMOKE_CALLS = ["curl", "curl", "curl", "curl", "nc", "nc", "nc"]
FAILING_SMOKES = [{"STUB_OPEN_PORT": "5432"}, {"STUB_HEALTH": ""}, {"STUB_NC_DEAD": "1"},
                  {"STUB_CREATE": answer("HTTP/2 201", HSTS, body="{}")}]  # fmt: skip


def finish(owner: Owner, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return owner.deploy("finish", *args, **env)


def test_finish_reads_the_digest_checks_the_image_smokes_then_resumes_once(owner: Owner) -> None:
    done = finish(owner, "v0.3")
    assert done.returncode == 0, done.stderr
    assert [c[0] for c in owner.calls()] == ["gh", "docker", "docker", "docker", *SMOKE_CALLS,
                                             "docker"]  # fmt: skip
    assert owner.calls("docker") == [*PULLS, resume(str(owner.env_file))]  # the image by digest
    assert [c[-1] for c in owner.calls("nc")] == ["443", "8000", "5432"]
    assert owner.calls("curl")[0][-1] == f"https://{DOMAIN}/health"
    assert "open" in done.stdout and owner.config() == ""  # no hook is POSTed


@pytest.mark.parametrize("failing", FAILING_SMOKES)
def test_a_failing_smoke_resumes_nothing_and_prints_the_rollback(
    owner: Owner, failing: dict[str, str]
) -> None:  # S8.2, report side: the restart of the previous version is the runbook's (D109)
    done = finish(owner, "v0.3", **failing)
    assert done.returncode == 1 and owner.calls("docker") == PULLS
    assert "nothing was resumed" in done.stderr and "paused (deploy)" in done.stderr
    assert "gh release view <previous version> --repo leanNunez/dale" in done.stderr
    assert '"$DALE_RENDER_DEPLOY_HOOK"' in done.stderr and "--config -" in done.stderr
    assert "imgURL=%s" in done.stderr
    assert "deploy/deploy.sh finish <previous version>" in done.stderr
    assert KEY not in done.stdout + done.stderr and "key=" not in done.stdout + done.stderr


def test_a_resume_handed_to_a_pending_reset_is_a_success_tried_once(owner: Owner) -> None:
    done = finish(owner, "v0.3", STUB_RESUME_EXIT="5")  # log D172
    assert done.returncode == 0 and owner.calls("docker")[3:] == [resume(str(owner.env_file))]
    assert "reset" in done.stdout


@pytest.mark.parametrize("status", ["1", "3", "125"])
def test_a_failed_resume_exits_1_without_a_retry(owner: Owner, status: str) -> None:
    done = finish(owner, "v0.3", STUB_RESUME_EXIT=status)  # a retry after a handback exits 3
    assert done.returncode == 1 and owner.calls("docker")[3:] == [resume(str(owner.env_file))]
    assert "do not retry" in done.stderr and "resume --if-reason deploy" in done.stderr
    assert ("another pause holds; nothing resumed" in done.stderr) == (status == "3")


def test_finish_first_smokes_and_resumes_nothing(owner: Owner) -> None:
    done = finish(owner, "--first", "v0.3")  # S8.1: a first deploy stays paused (initial)
    assert done.returncode == 0, done.stderr
    assert [c[0] for c in owner.calls()] == SMOKE_CALLS  # no gh, no docker
    assert "paused (initial)" in done.stdout


@pytest.mark.parametrize("failing", FAILING_SMOKES[:2])
def test_a_failing_first_smoke_resumes_nothing(owner: Owner, failing: dict[str, str]) -> None:
    done = finish(owner, "--first", "v0.3", **failing)
    assert done.returncode == 1 and owner.calls("docker") == owner.calls("gh") == []
    assert "paused (initial)" in done.stderr and "previous version" in done.stderr


@pytest.mark.parametrize("first", [[], ["--first"]])
@pytest.mark.parametrize("domain", ["", "Demo.example.com", "demo", "a b.com"])
def test_finish_needs_a_good_domain_before_gh_or_docker(
    owner: Owner, first: list[str], domain: str
) -> None:  # with or without a hook: the smoke reads the domain
    for hook in (HOOK, ""):
        done = finish(owner, *first, "v0.3", DALE_DOMAIN=domain, DALE_RENDER_DEPLOY_HOOK=hook)
        assert done.returncode == 2 and owner.calls() == []


@pytest.mark.parametrize("first", [[], ["--first"]])
def test_finish_needs_a_good_owner_env_file_before_gh_or_docker(
    owner: Owner, tmp_path: Path, first: list[str]
) -> None:
    for path in bad_env_files(tmp_path)[:5]:
        done = finish(owner, *first, "v0.3", DALE_OWNER_ENV_FILE=path)
        assert done.returncode == 2 and owner.calls() == [] and "DALE_OWNER_ENV_FILE" in done.stderr


@pytest.mark.parametrize("hook", ["", "https://evil.example/?key=" + KEY, HOOK])
def test_finish_never_reads_or_shows_the_hook(owner: Owner, hook: str) -> None:
    done = finish(owner, "v0.3", DALE_RENDER_DEPLOY_HOOK=hook)  # unset, malformed or valid
    assert done.returncode == 0, done.stderr
    assert KEY not in done.stdout + done.stderr and owner.config() == ""


@pytest.mark.parametrize("shellopts", [None, "allexport:xtrace"])
def test_finish_hands_the_hook_to_no_program_and_no_trace(
    owner: Owner, shellopts: str | None
) -> None:
    env = {} if shellopts is None else {"SHELLOPTS": shellopts}
    done = owner.bash(["-x", str(DEPLOY), "finish", "v0.3"], env)
    assert done.returncode == 0, done.stderr
    assert KEY not in done.stdout + done.stderr
    assert not owner.log.with_name(owner.log.name + ".leak").exists()


@pytest.mark.parametrize(
    "failing",
    [{"STUB_GH_EXIT": "1"}, {"STUB_BODY": f"{DIGEST}\n{OTHER}"}, {"STUB_PULL_EXIT": "1"},
     {"STUB_REPO_DIGESTS": f"ghcr.io/leannunez/dale@{OTHER}"}],
)  # fmt: skip
def test_finish_on_an_unchecked_image_smokes_and_resumes_nothing(
    owner: Owner, failing: dict[str, str]
) -> None:  # the resume runs only in the released image, pinned by digest (D182, S8.5)
    done = finish(owner, "v0.3", **failing)
    assert done.returncode == 1 and owner.calls("curl") == owner.calls("nc") == []
    assert resume(str(owner.env_file)) not in owner.calls("docker")


# 16b.2: the smoke check.


def test_a_healthy_demo_passes_the_smoke(owner: Owner) -> None:
    done = owner.smoke(DOMAIN)
    assert done.returncode == 0, done.stderr
    assert [c[1:] for c in owner.calls("nc")] == [
        ["-z", "-w", "5", DOMAIN, port] for port in ("443", "8000", "5432")
    ]  # the first is the positive control: the same name and machine reach the HTTPS port


def test_an_nc_that_reaches_nothing_cannot_pass_the_smoke(owner: Owner) -> None:
    done = owner.smoke(DOMAIN, STUB_NC_DEAD="1")  # DNS, an unsupported -z, no route: never closed
    assert done.returncode == 2 and "443" in done.stderr
    assert [c[-1] for c in owner.calls("nc")] == ["443"]


def test_the_smoke_calls_only_health_the_page_and_the_create_route_with_an_empty_body(
    owner: Owner,
) -> None:  # the smoke never reaches the model (demo-operations S7.2)
    owner.smoke(DOMAIN)
    calls = [c[1:] for c in owner.calls("curl")]
    assert [c[-1] for c in calls] == [
        f"https://{DOMAIN}/health", f"https://{DOMAIN}/", f"http://{DOMAIN}/health",
        f"https://{DOMAIN}/v1/conversations",
    ]  # fmt: skip
    *reads, create = calls
    for argv in calls:  # -q first: no ~/.curlrc (it could say `insecure`); no proxy in the way
        assert argv[0] == "-q" and any(argv[i : i + 2] == ["--noproxy", "*"] for i in range(9))
    for argv in calls:
        assert not {"-k", "--insecure", "-L", "--location"} & set(argv)
    for argv in reads:  # read-only: no method, no body
        assert not {"-X", "--request", "-d", "--data", "--data-raw"} & set(argv)
    for flag, value in [("-X", "POST"), ("--data-raw", "{}"), ("-H", f"Origin: https://{DOMAIN}"),
                        ("-H", "Content-Type: application/json")]:  # fmt: skip
        assert any(create[i : i + 2] == [flag, value] for i in range(len(create)))
    assert sum(argv in {"--data-raw", "-d", "--data"} for argv in create) == 1


def without(name: str, response: str) -> str:
    return "\r\n".join(line for line in response.split("\r\n") if not line.lower().startswith(name))


@pytest.mark.parametrize("variable", ["STUB_HEALTH", "STUB_PAGE", "STUB_CREATE"])
def test_a_response_without_hsts_fails_the_smoke(owner: Owner, variable: str) -> None:  # S9.3
    done = owner.smoke(DOMAIN, **{variable: without("strict", ANSWERS[variable])})
    assert done.returncode == 1 and "HSTS" in done.stderr


def test_an_hsts_of_max_age_0_fails_the_smoke(owner: Owner) -> None:
    page = answer("HTTP/2 200", ("strict-transport-security", "max-age=0"), CSP)
    assert owner.smoke(DOMAIN, STUB_PAGE=page).returncode == 1


@pytest.mark.parametrize("first, passes", [("max-age=0", False), ("max-age=31536000", True)])
def test_the_first_of_two_hsts_headers_is_the_one_read(
    owner: Owner, first: str, passes: bool
) -> None:
    second = "max-age=31536000" if first == "max-age=0" else "max-age=0"
    page = answer("HTTP/2 200", (HSTS[0], first), (HSTS[0], second), CSP)
    assert (owner.smoke(DOMAIN, STUB_PAGE=page).returncode == 0) == passes


def test_hsts_directive_names_are_read_in_any_case(owner: Owner) -> None:  # RFC 6797 6.1
    page = answer("HTTP/2 200", (HSTS[0], "Max-Age=31536000"), CSP)
    assert owner.smoke(DOMAIN, STUB_PAGE=page).returncode == 0


@pytest.mark.parametrize(
    "create",
    [answer("HTTP/2 201", HSTS, body='{"conversation_id":"3f2a","seq":0,"error":null}'),
     answer("HTTP/2 403", HSTS, body=REFUSED.replace("notice_not_accepted", "forbidden_origin")),
     answer("HTTP/2 503", HSTS, body=REFUSED), answer("HTTP/2 403", HSTS)],
)  # fmt: skip
def test_a_create_not_answering_notice_not_accepted_fails_the_smoke(
    owner: Owner, create: str
) -> None:  # S9.2: a host in local mode creates the conversation
    done = owner.smoke(DOMAIN, STUB_CREATE=create)
    assert done.returncode == 1 and "notice_not_accepted" in done.stderr


@pytest.mark.parametrize("status", ["301 Moved Permanently", "308 Permanent Redirect"])
def test_a_permanent_redirect_to_https_passes(owner: Owner, status: str) -> None:
    http = answer(f"HTTP/1.1 {status}", ("location", f"https://{DOMAIN}/health"))
    assert owner.smoke(DOMAIN, STUB_HTTP=http).returncode == 0


@pytest.mark.parametrize(
    "http",
    [answer("HTTP/1.1 200 OK", HSTS), answer("HTTP/1.1 302 Found", ("Location", f"https://{DOMAIN}/")),
     answer("HTTP/1.1 308 Permanent Redirect", ("Location", f"http://{DOMAIN}/health")),
     answer("HTTP/1.1 308 Permanent Redirect", ("Location", "https://other.example/")),
     answer("HTTP/1.1 308 Permanent Redirect", ("Location", f"https://{DOMAIN}.other.example/")),
     answer("HTTP/1.1 308 Permanent Redirect")],
)  # fmt: skip
def test_http_not_redirected_to_https_fails_the_smoke(owner: Owner, http: str) -> None:
    done = owner.smoke(DOMAIN, STUB_HTTP=http)
    assert done.returncode == 1 and "HTTPS" in done.stderr


@pytest.mark.parametrize(
    "page",
    [without("content-security", ANSWERS["STUB_PAGE"]),
     answer("HTTP/2 200", HSTS, ("Content-Security-Policy", "img-src *")),
     answer("HTTP/2 404", HSTS, CSP)],
)  # fmt: skip
def test_a_page_without_its_csp_fails_the_smoke(owner: Owner, page: str) -> None:  # S6.3
    done = owner.smoke(DOMAIN, STUB_PAGE=page)
    assert done.returncode == 1 and "/" in done.stderr


@pytest.mark.parametrize("health", ["", answer("HTTP/2 503", HSTS), answer("HTTP/2 200", HSTS)[:6]])
def test_an_unhealthy_host_fails_the_smoke(owner: Owner, health: str) -> None:
    assert owner.smoke(DOMAIN, STUB_HEALTH=health).returncode == 1


def test_no_answer_fails_the_smoke(owner: Owner) -> None:
    assert owner.smoke(DOMAIN, STUB_CURL_EXIT="6").returncode == 1


@pytest.mark.parametrize("port", ["8000", "5432"])
def test_a_connectable_app_or_database_port_fails_the_smoke(owner: Owner, port: str) -> None:
    done = owner.smoke(DOMAIN, STUB_OPEN_PORT=port)  # S9.1
    assert done.returncode == 1 and port in done.stderr


def test_without_nc_the_smoke_cannot_pass(owner: Owner) -> None:
    (owner.bin / "nc").unlink()
    done = owner.smoke(DOMAIN, PATH=str(owner.bin))  # a missing nc must not read as "closed"
    assert done.returncode == 2 and owner.calls() == []  # no stub ran, under any name


@pytest.mark.parametrize(
    "args",
    [[""], ["Demo.example.com"], ["demo"], ["-x.example.com"], ["demo..example.com"],
     ["demo.example.com."], ["demo.example.com:443"], ["https://demo.example.com"],
     ["demo.example.com/x"], ["demo.example.com\n"], ["demo.example.com;id"], ["a b.com"],
     ["a" * 64 + ".com"], [("a" * 63 + ".") * 3 + "a" * 58 + ".com"], [], [DOMAIN, DOMAIN]],
)  # fmt: skip
def test_the_smoke_refuses_a_domain_that_is_not_a_hostname(owner: Owner, args: list[str]) -> None:
    done = owner.smoke(*args)
    assert done.returncode == 2 and owner.calls() == []
