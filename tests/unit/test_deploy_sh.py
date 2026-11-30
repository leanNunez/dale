"""`deploy/deploy.sh` and `deploy/smoke.sh` (slice 16b; design §9; G8 S8.1, S8.2 report side, G9
S9.1-S9.3, G6 S6.3 public side; log D178-D182): the owner's half of a deploy. Stub `gh`, `ssh`,
`curl` and `nc` first on `PATH` log their argv one field a tab; nothing reaches a network, a
server or a key. `curl` answers each URL with a canned response (status line, headers, body)."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEPLOY, SMOKE = ROOT / "deploy" / "deploy.sh", ROOT / "deploy" / "smoke.sh"
SERVER = ROOT / "deploy" / "server" / "dale-deploy.sh"
BASH = shutil.which("bash") or "/bin/bash"
DOMAIN, DESTINATION = "demo.example.com", "owner@dale-server"
DIGEST, OTHER = "sha256:" + "a" * 64, "sha256:" + "b" * 64
FIRST = "first deploy: the demo stays paused (initial) until the owner resumes it by hand"
LOG = '(printf %s "$(basename "$0")"; printf "\\t%s" "$@"; echo) >> "$STUB_LOG"\n'
STUBS = {
    "gh": f'#!/bin/sh\n{LOG}printf "%s\\n" "$STUB_BODY"\nexit "${{STUB_GH_EXIT:-0}}"\n',
    "ssh": f"""#!/bin/sh
{LOG}case "$*" in
  *" resume "*) echo "resume: done; running"; exit "${{STUB_RESUME_EXIT:-0}}" ;;
esac
printf '%s\\n' "$STUB_DEPLOY_SAID"
exit "${{STUB_DEPLOY_EXIT:-0}}"
""",
    "curl": f"""#!/bin/sh
{LOG}case "$*" in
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
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "STUB_LOG": str(self.log),
            "STUB_BODY": f"Image: ghcr.io/leannunez/dale@{DIGEST}",
            "STUB_DEPLOY_SAID": f"pause: done; paused (deploy) since now\ndeployed v0.3 ({DIGEST})",
            "DALE_DEPLOY_SSH": DESTINATION,
            "DALE_DOMAIN": DOMAIN,
            **ANSWERS,
        }

    def run(self, script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(script), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def deploy(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(DEPLOY, *args, **env)

    def smoke(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(SMOKE, *args, **env)

    def calls(self, program: str | None = None) -> list[list[str]]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        calls = [line.split("\t") for line in lines]
        return [c for c in calls if program is None or c[0] == program]


@pytest.fixture
def owner(tmp_path: Path) -> Owner:
    return Owner(tmp_path)


def remote(*words: str) -> list[str]:
    return ["ssh", "--", DESTINATION, "sudo", "/opt/dale/dale-deploy", *words]


# 16b.1: the owner's deploy script.


@pytest.mark.parametrize(
    "args",
    [["v0.3;rm -rf /"], ["v0.3\n"], ["$(id)"], ["xv0.3"], ["v0.3x"], ["0.3"], ["v0"],
     ["v0.3.1.2"], ["-v0.3"], [""], [], ["v0.3", "v0.4"]],
)  # fmt: skip
def test_a_bad_version_is_refused_before_gh_or_ssh(owner: Owner, args: list[str]) -> None:
    done = owner.deploy(*args)
    assert done.returncode == 2 and owner.calls() == []
    assert "rm -rf" not in done.stderr and "$(id)" not in done.stderr


@pytest.mark.parametrize(
    "destination",
    ["", "-oProxyCommand=id", "owner@-oProxyCommand=id", "owner@host;id", "owner@host id",
     "owner@@host", "@host", "owner@", "owner@host\n", "owner@host:22", "Owner@host",
     "owner@host/x", "owner@.host", "owner@host$(id)"],
)  # fmt: skip
def test_a_bad_ssh_destination_is_refused_before_gh_or_ssh(owner: Owner, destination: str) -> None:
    done = owner.deploy("v0.3", DALE_DEPLOY_SSH=destination)
    assert done.returncode == 2 and owner.calls() == []


@pytest.mark.parametrize("destination", ["dale", "owner@dale-server", "deploy_1@203.0.113.7"])
def test_a_user_at_host_or_a_host_alias_is_the_destination(owner: Owner, destination: str) -> None:
    done = owner.deploy("v0.3", DALE_DEPLOY_SSH=destination)
    assert done.returncode == 0, done.stderr
    assert [c[2] for c in owner.calls("ssh")] == [destination, destination]


@pytest.mark.parametrize("domain", ["", "Demo.example.com", "demo", "-x.example.com", "a b.com"])
def test_a_bad_domain_is_refused_before_gh_or_ssh(owner: Owner, domain: str) -> None:
    done = owner.deploy("v0.3", DALE_DOMAIN=domain)
    assert done.returncode == 2 and owner.calls() == []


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
    done = owner.deploy("v0.3", STUB_BODY=body)
    assert done.returncode == 1 and owner.calls("ssh") == [] and "sha256" in done.stderr


def test_an_unreadable_release_deploys_nothing(owner: Owner) -> None:
    done = owner.deploy("v0.3", STUB_GH_EXIT="1")
    assert done.returncode == 1 and owner.calls("ssh") == []


def test_the_remote_commands_are_the_server_script_with_the_version_and_digest(
    owner: Owner,
) -> None:  # S8.1: a server path after `--`, never a repository file or an ssh option
    done = owner.deploy("v0.3")
    assert done.returncode == 0, done.stderr
    assert owner.calls("ssh") == [remote("v0.3", DIGEST), remote("resume", "v0.3", DIGEST)]
    assert "deployed v0.3" in done.stdout + done.stderr


def test_the_resume_runs_once_after_the_whole_smoke(owner: Owner) -> None:
    owner.deploy("v0.3")
    programs = [c[0] for c in owner.calls()]
    assert programs == ["gh", "ssh", "curl", "curl", "curl", "curl", "nc", "nc", "nc", "ssh"]


def test_a_first_deploy_is_not_resumed(owner: Owner) -> None:
    done = owner.deploy("v0.3", STUB_DEPLOY_SAID=f"deployed v0.3 ({DIGEST})\n{FIRST}")
    assert done.returncode == 0, done.stderr
    assert owner.calls("ssh") == [remote("v0.3", DIGEST)] and len(owner.calls("nc")) == 3
    assert "paused (initial)" in done.stdout


def test_the_first_deploy_line_is_the_one_the_server_script_prints() -> None:
    assert f'echo "{FIRST}"' in SERVER.read_text()


def test_a_resume_handed_to_a_pending_reset_is_a_success_tried_once(owner: Owner) -> None:
    done = owner.deploy("v0.3", STUB_RESUME_EXIT="5")  # log D172, D177
    assert done.returncode == 0 and len(owner.calls("ssh")) == 2
    assert "reset" in done.stdout


@pytest.mark.parametrize("status", ["1", "3", "255"])
def test_a_failed_resume_exits_1_without_a_retry(owner: Owner, status: str) -> None:
    done = owner.deploy("v0.3", STUB_RESUME_EXIT=status)
    assert done.returncode == 1 and len(owner.calls("ssh")) == 2
    assert "resume --if-reason deploy" in done.stderr and "runbook" in done.stderr
    assert ("another pause holds; nothing resumed" in done.stderr) == (status == "3")


@pytest.mark.parametrize(
    "failing", [{"STUB_OPEN_PORT": "5432"}, {"STUB_HEALTH": ""}, {"STUB_NC_DEAD": "1"}]
)
def test_a_failing_smoke_resumes_nothing_and_names_the_rollback(
    owner: Owner, failing: dict[str, str]
) -> None:  # S8.2, report side: the restart of `previous` is the runbook's (log D109)
    done = owner.deploy("v0.3", **failing)
    assert done.returncode == 1 and owner.calls("ssh") == [remote("v0.3", DIGEST)]
    assert "paused (deploy)" in done.stderr
    assert "runbook" in done.stderr and "previous" in done.stderr


@pytest.mark.parametrize("status", ["1", "2", "255"])
def test_a_failed_server_deploy_runs_no_smoke_and_no_resume(owner: Owner, status: str) -> None:
    done = owner.deploy("v0.3", STUB_DEPLOY_EXIT=status)
    assert done.returncode == 1 and [c[0] for c in owner.calls()] == ["gh", "ssh"]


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
