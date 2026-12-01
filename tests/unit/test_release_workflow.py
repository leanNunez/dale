"""The tag-only release workflow (release-gate G1, G2, G6, G7; design §9, §11 push state; task
15c.1). The YAML is parsed and its shell steps run against temporary repositories, so a check
counts only if it would fail the run."""

import hashlib
import itertools
import json
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
TEXT = (WORKFLOWS / "release.yml").read_text()
DOC: dict[Any, Any] = yaml.safe_load(TEXT)
JOBS: dict[str, Any] = DOC["jobs"]
ORDER = ["on-main", "ci", "report", "image", "release"]
DIGEST = "sha256:" + "a1" * 32


def steps(job: str) -> list[dict[str, Any]]:
    return list(JOBS[job].get("steps", []))


def run_of(job: str, key: str) -> str:
    [code] = [str(s["run"]) for s in steps(job) if key in s.get("run", "")]
    return code


def bash(code: str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """The step as Actions runs it with `shell: bash`."""
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", code],
        cwd=cwd,
        env={"PATH": "/usr/bin:/bin", "HOME": str(cwd), **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_only_trigger_is_a_pushed_v_tag() -> None:
    """S1.3: PyYAML reads the `on` key as True."""
    assert set(DOC) - {"name", True, "permissions", "defaults", "jobs"} == set()
    assert DOC[True] == {"push": {"tags": ["v*"]}}
    for banned in ("pull_request_target", "workflow_run", "workflow_dispatch", "schedule"):
        assert banned not in TEXT


def test_the_jobs_run_in_one_chain_through_needs() -> None:
    """S1.1, S1.2, S2.1: each job needs the one before it, so a failure stops the rest."""
    assert list(JOBS) == ORDER
    assert "needs" not in JOBS["on-main"]
    for before, job in itertools.pairwise(ORDER):
        assert JOBS[job]["needs"] == before, job
        assert "if" not in JOBS[job], job  # no `always()` or `!cancelled()` around a failure


def test_the_ci_job_reruns_the_whole_ci_workflow_with_no_secret() -> None:
    """S2.1: the reusable CI workflow at the tagged commit, replay evals included."""
    ci = JOBS["ci"]
    assert ci["uses"] == "./.github/workflows/ci.yml"
    assert set(ci) == {"needs", "permissions", "uses"}  # no `secrets: inherit`, no `with`
    called = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    assert "workflow_call" in called[True]
    assert {"lint", "types", "arch", "test", "evals", "web", "secrets"} <= set(called["jobs"])


def test_write_permissions_are_packages_on_image_and_contents_on_release_only() -> None:
    assert DOC["permissions"] == {}
    for name, job in JOBS.items():
        perms = job["permissions"]
        writes = {scope for scope, level in perms.items() if level != "read"}
        want = {"image": {"packages"}, "release": {"contents"}}.get(name, set())
        assert writes == want, name
        assert all(level in ("read", "write") for level in perms.values()), name
    assert JOBS["image"]["permissions"] == {"contents": "read", "packages": "write"}
    assert JOBS["release"]["permissions"] == {"contents": "write"}


EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
TOKEN = re.compile(r"\bsecrets\.GITHUB_TOKEN(?![\w.\[-])")


def stray_secret_refs(text: str) -> list[str]:
    """Each `${{ }}` expression that names `secrets` in any way but exactly `secrets.GITHUB_TOKEN`
    (the whole store, an index, another name, another case)."""
    return [
        expr.strip()
        for expr in EXPRESSION.findall(text)
        if re.search(r"\bsecrets\b", TOKEN.sub("", expr), re.IGNORECASE)
    ]


def conditions(doc: dict[Any, Any]) -> list[str]:
    """The `if:` values, which Actions reads as expressions without `${{ }}`."""
    found = []
    for job in doc["jobs"].values():
        found += [job["if"]] if "if" in job else []
        found += [s["if"] for s in job.get("steps", []) if "if" in s]
    return [f"${{{{ {condition} }}}}" for condition in found]


@pytest.mark.parametrize(
    ("text", "stray"),
    [
        ("${{ secrets.GITHUB_TOKEN }}", 0),
        ("a ${{ github.ref_name }} ${{ secrets.GITHUB_TOKEN }}", 0),
        ("${{ secrets }}", 1),
        ("${{ toJSON(" + "secrets) }}", 1),
        ("${{ secrets['X'] }}", 1),
        ('${{ secrets["GITHUB_TOKEN"] }}', 1),
        ("${{ secrets.OTHER }}", 1),
        ("${{ secrets.GITHUB_TOKEN_2 }}", 1),
        ("${{ secrets.GITHUB_TOKEN.x }}", 1),
        ("${{ SECRETS.GITHUB_TOKEN }}", 1),
        ("${{ format('{0}', secrets) }}", 1),
        ("${{ secrets.GITHUB_TOKEN || secrets.OTHER }}", 1),
        ("${{\n  secrets.OTHER\n}}", 1),
        ("${{ secrets.DALE_" + "ANTHROPIC_KEY }}", 1),
    ],
)
def test_the_secret_check_accepts_only_the_workflow_token(text: str, stray: int) -> None:
    assert len(stray_secret_refs(text)) == stray


def test_the_only_credential_is_the_workflow_token_and_nothing_reaches_a_server() -> None:
    """S7.2 and G7 for every workflow: no other secret in any expression, no inherited secrets,
    no SSH."""
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        text = path.read_text()
        doc = yaml.safe_load(text)
        assert stray_secret_refs(text) == [], path.name
        assert stray_secret_refs("\n".join(conditions(doc))) == [], path.name
        assert not [name for name, job in doc["jobs"].items() if "secrets" in job], path.name
        assert "secrets" not in json.dumps(doc[True].get("workflow_call")), path.name
        assert "ssh" not in text.lower(), path.name
    assert TEXT.count("secrets.GITHUB_TOKEN") == 3  # the release check, the GHCR login, the release


def test_the_token_is_given_only_to_the_steps_that_use_it() -> None:
    holders = [
        (name, s.get("name"))
        for name in JOBS
        for s in steps(name)
        if "secrets." in json.dumps(s.get("env", {}))
    ]
    assert holders == [
        ("image", "Refuse a tag that already has a release"),
        ("image", "Push to GHCR"),
        ("release", "Create the release"),
    ]
    assert all("secrets." not in json.dumps(job.get("env", {})) for job in JOBS.values())


def test_no_expression_is_written_into_a_shell_step() -> None:
    """Untrusted values (the tag, refs) reach `run:` only through `env:` and quoted."""
    for name in JOBS:
        for step in steps(name):
            assert "${{" not in step.get("run", ""), (name, step.get("name"))
    assert DOC["defaults"] == {"run": {"shell": "bash"}}  # -eo pipefail on every step


def test_every_action_is_pinned_by_a_full_commit_sha() -> None:
    """In ci.yml too: the release runs it."""
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text())
        for name, job in doc["jobs"].items():
            for use in [s["uses"] for s in job.get("steps", []) if "uses" in s]:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", use), (path.name, name, use)


def test_every_checkout_in_every_workflow_keeps_no_credential() -> None:
    """None of them pushes or fetches again, so the token is not left in `.git/config`."""
    seen = 0
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] is False, (path.name, name)
                    seen += 1
    assert seen >= 12


def test_no_step_or_job_fails_open_and_no_release_step_is_conditional() -> None:
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        for name, job in yaml.safe_load(path.read_text())["jobs"].items():
            assert "continue-on-error" not in job, (path.name, name)
            for step in job.get("steps", []):
                assert "continue-on-error" not in step, (path.name, name, step)
                assert path.name != "release.yml" or "if" not in step, (name, step)
    assert "|| true" not in TEXT and "set +e" not in TEXT


def test_jobs_with_steps_have_a_timeout_and_install_uv_only_to_use_it() -> None:
    for name in JOBS:
        if name == "ci":
            continue  # a reusable-workflow call takes no timeout; ci.yml sets one per job
        assert 0 < JOBS[name]["timeout-minutes"] <= 30, name
        uses_uv = any("setup-uv" in s.get("uses", "") for s in steps(name))
        assert uses_uv == any(s.get("run", "").startswith("uv ") for s in steps(name)), name


def test_the_workflow_never_names_the_model_api() -> None:
    """S2.2: the evals inside the CI workflow replay offline (test_ci_workflow.py); here nothing
    else could call the model."""
    lowered = TEXT.lower()
    for word in ("anthropic", "claude", "--live", "--record", "pytest evals", "api_" + "key"):
        assert word not in lowered, word


# The tag and on-main checks (G1; design §11 push state), run as the job runs them.
TAG_OK = ["v0.3", "v1.2.3", "v10.0"]
TAG_BAD = ["v0.3;rm -rf /", "v0.3\nx", "v1", "0.3", "v0.3.1.2", "v0.3-rc1", "main", "", "xv0.3"]


def test_the_tag_is_checked_against_the_regex_before_anything_else() -> None:
    first = steps("on-main")[0]
    assert "run" in first and "TAG" in first["run"]
    for name in ORDER:
        if name != "ci":
            assert JOBS[name]["env"]["TAG"] == "${{ github.ref_name }}", name


@pytest.mark.parametrize(("tag", "ok"), [(t, True) for t in TAG_OK] + [(t, False) for t in TAG_BAD])
def test_the_tag_check(tmp_path: Path, tag: str, ok: bool) -> None:
    result = bash(steps("on-main")[0]["run"], tmp_path, TAG=tag)
    assert (result.returncode == 0) is ok
    assert tag.strip() == "" or tag not in result.stdout + result.stderr  # never echoed


def git(repo: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        [*cmd, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def clone(tmp_path: Path) -> tuple[Path, str, str]:
    """A clone as checkout leaves it: `origin/main`, and a commit on a branch off main."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "commit", "-q", "--allow-empty", "-m", "a")
    on_main = git(origin, "rev-parse", "HEAD")
    git(origin, "switch", "-q", "-c", "side")
    git(origin, "commit", "-q", "--allow-empty", "-m", "b")
    off_main = git(origin, "rev-parse", "HEAD")
    git(tmp_path, "clone", "-q", "--no-checkout", str(origin), "work")
    return tmp_path / "work", on_main, off_main


def on_main_check(work: Path, commit: str) -> int:
    git(work, "checkout", "-q", "--detach", commit)
    return bash(run_of("on-main", "merge-base"), work).returncode


def test_a_tag_on_main_continues_and_one_off_main_fails(clone: tuple[Path, str, str]) -> None:
    """S1.1 and S1.2, with the whole history checked out (no credential kept)."""
    work, on_main, off_main = clone
    assert on_main_check(work, on_main) == 0
    assert on_main_check(work, off_main) != 0
    [checkout] = [s for s in steps("on-main") if "uses" in s]
    assert checkout["with"]["fetch-depth"] == 0
    names = [s.get("name", s.get("uses")) for s in steps("on-main")]
    assert names.index(checkout["uses"]) < len(names) - 1  # the check runs after the checkout


def test_on_main_fails_closed_without_a_main_branch(clone: tuple[Path, str, str]) -> None:
    work, on_main, _ = clone
    git(work, "update-ref", "-d", "refs/remotes/origin/main")
    assert on_main_check(work, on_main) != 0


def test_the_report_job_runs_the_release_check_on_the_whole_history() -> None:
    """G3-G5: check_release.py reads the history and the tag, and fails closed on a shallow
    clone, so the checkout must fetch everything (review of 15a)."""
    [checkout] = [s for s in steps("report") if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["fetch-depth"] == 0
    assert run_of("report", "check_release") == (
        'uv run --locked python scripts/check_release.py "$TAG"'
    )


# The image (G6): built, scanned, pushed, and its digest handed to the release.
def test_the_image_is_scanned_before_it_is_pushed_and_its_digest_is_an_output() -> None:
    runs = [s.get("run", "") for s in steps("image")]
    keys = ("docker build", "docker export", "scripts/scan_image.sh", "docker push")
    order = [next(i for i, run in enumerate(runs) if key in run) for key in keys]
    assert order == sorted(order)
    assert runs[order[2]].count("scan_image.sh") == 2  # the filesystem and the config
    assert JOBS["image"]["outputs"] == {"digest": "${{ steps.push.outputs.digest }}"}
    [push] = [s for s in steps("image") if s.get("id") == "push"]
    assert "docker push" in push["run"] and "GITHUB_OUTPUT" in push["run"]


# Spelled in pieces: the repository's own key guard and gitleaks read this file.
KEY = "sk-" + "ant-" + "api03-" + "Ab1_-" * 8
SCAN_LINES = [
    'bash scripts/scan_image.sh "$rootfs"',
    'bash scripts/scan_image.sh --config "$image"',
]


def test_the_scan_command_lines_are_pinned_and_cannot_be_ignored() -> None:
    """The filesystem and the image config (ENV, ARG defaults, LABEL) each get one scan whose
    failure fails the step."""
    run = run_of("image", "scan_image.sh")
    assert [line.strip() for line in run.splitlines() if "scan_image" in line] == SCAN_LINES
    assert not any(loose in run for loose in ("||", "set +e", "&&", "if "))
    assert not any(c in line for line in run.splitlines() if "scan_image" in line for c in ";|&")


def scan_step(tmp_path: Path, inspect: str, history: str) -> subprocess.CompletedProcess[str]:
    """The scan step with a stub `docker`: an empty export, the given config, the given history."""
    (tmp_path / "inspect").write_text(inspect)
    (tmp_path / "history").write_text(history)
    log = tmp_path / "docker.log"
    body = f"""echo "$*" >> {log}
case "$1" in
  create) echo cid ;;
  export) tar -cf - -T /dev/null ;;
  rm) ;;
  image) cat {tmp_path}/inspect ;;
  history) cat {tmp_path}/history ;;
  *) exit 64 ;;
esac"""
    stub(tmp_path / "bin", "docker", body)
    [step] = [s for s in steps("image") if "scan_image.sh" in s.get("run", "")]
    env = {"TAG": "v0.3", "REPOSITORY": "Owner/Dale", "RUNNER_TEMP": str(tmp_path)}
    return bash(step["run"], ROOT, **env, PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin")


def test_the_scan_step_reads_the_filesystem_the_config_and_the_history(tmp_path: Path) -> None:
    result = scan_step(tmp_path, '[{"Config": {"Env": ["PATH=/usr/bin"]}}]', "RUN pip install")
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "docker.log").read_text().splitlines()
    assert "image inspect ghcr.io/owner/dale:v0.3" in calls
    assert "history --no-trunc ghcr.io/owner/dale:v0.3" in calls


@pytest.mark.parametrize(
    ("inspect", "history"),
    [
        (f'[{{"Config": {{"Env": ["K={KEY}"]}}}}]', "RUN pip install"),
        (f'[{{"Config": {{"Labels": {{"k": "{KEY}"}}}}}}]', "RUN pip install"),
        ('[{"Config": {}}]', f"ARG K={KEY}"),
        ('[{"Config": {}}]', f"ENV K={KEY}"),
    ],
)
def test_a_key_in_the_image_config_or_history_stops_the_step(
    tmp_path: Path, inspect: str, history: str
) -> None:
    result = scan_step(tmp_path, inspect, history)
    assert result.returncode != 0
    assert KEY not in result.stdout + result.stderr


def stub(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def push_step(tmp_path: Path, repo_digests: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    """The push step with a stub `docker` that answers `inspect` with `repo_digests`."""
    log, out = tmp_path / "docker.log", tmp_path / "output"
    out.write_text("")
    answer = repo_digests.replace("'", "")
    body = f"echo \"$*\" >> {log}\n[ \"$1\" = inspect ] && printf '%s' '{answer}'\nexit 0"
    stub(tmp_path / "bin", "docker", body)
    [step] = [s for s in steps("image") if s.get("id") == "push"]
    env = {"TAG": "v0.3", "REPOSITORY": "Owner/Dale", "ACTOR": "owner", "GITHUB_OUTPUT": str(out)}
    env |= {"GITHUB_TOKEN": "t", "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
    return bash(step["run"], tmp_path, **env), out


def test_the_push_step_records_the_digest_of_the_pushed_tag(tmp_path: Path) -> None:
    """S6.1: the digest GHCR gave the lowercased `ghcr.io/<repo>:<tag>`."""
    result, out = push_step(tmp_path, f"ghcr.io/owner/dale@{DIGEST}")
    assert result.returncode == 0, result.stderr
    assert out.read_text() == f"digest={DIGEST}\n"
    calls = (tmp_path / "docker.log").read_text().splitlines()
    assert "push ghcr.io/owner/dale:v0.3" in calls
    assert calls[0].startswith("login ghcr.io") and calls[-1] == "logout ghcr.io"


@pytest.mark.parametrize(
    "repo_digests",
    [
        "",
        "ghcr.io/owner/dale@sha256:abc",
        f"ghcr.io/other/dale@{DIGEST}",
        f"ghcr.io/owner/dale@{DIGEST}\nghcr.io/owner/dale@{DIGEST}",
        f"ghcr.io/owner/dale@{DIGEST.upper()}",
    ],
)
def test_the_push_step_fails_without_exactly_one_digest(tmp_path: Path, repo_digests: str) -> None:
    result, out = push_step(tmp_path, repo_digests)
    assert result.returncode != 0
    assert out.read_text() == ""


SHA = "c0" * 20
TAG_OBJECT = "7a" * 20
OTHER = "e5" * 20


def release_step(
    tmp_path: Path, digest: str, refs: str = f"{SHA}\trefs/tags/v0.3", git_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """The release step with stub `gh` and `git`; `git ls-remote` prints `refs`."""
    log = tmp_path / "gh.log"
    stub(tmp_path / "bin", "gh", f'printf "%s\\0" "$@" > {log}')
    (tmp_path / "refs").write_text(refs)
    git_body = (
        f'printf "%s\\0" "$@" > {tmp_path / "git.log"}; cat {tmp_path / "refs"}; exit {git_exit}'
    )
    stub(tmp_path / "bin", "git", git_body)
    [step] = steps("release")
    assert step["name"] == "Create the release"
    env = {"TAG": "v0.3", "REPOSITORY": "Owner/Dale", "DIGEST": digest, "GH_TOKEN": "tok3n"}
    env |= {"GITHUB_SHA": SHA, "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
    return bash(step["run"], tmp_path, **env), log


def test_the_release_body_holds_the_digest_once(tmp_path: Path) -> None:
    """S6.1: the owner's deploy script reads exactly one digest from the body (task 16b.1)."""
    result, log = release_step(tmp_path, DIGEST)
    assert result.returncode == 0, result.stderr
    argv = log.read_text().split("\0")[:-1]
    assert argv[:2] == ["release", "create"] and argv[2] == "v0.3"
    assert "--verify-tag" in argv
    notes = argv[argv.index("--notes") + 1]
    assert re.findall(r"sha256:[0-9a-f]{64}", notes) == [DIGEST]
    assert f"ghcr.io/owner/dale@{DIGEST}" in notes
    assert JOBS["release"]["env"]["DIGEST"] == "${{ needs.image.outputs.digest }}"


@pytest.mark.parametrize("digest", ["", "sha256:abc", f"{DIGEST}\nsha256:{'b' * 64}", "latest"])
def test_the_release_refuses_a_digest_that_is_not_one_sha256(tmp_path: Path, digest: str) -> None:
    result, log = release_step(tmp_path, digest)
    assert result.returncode != 0
    assert not log.exists()


@pytest.mark.parametrize(
    "refs",
    [
        f"{SHA}\trefs/tags/v0.3",  # a lightweight tag on this commit
        f"{TAG_OBJECT}\trefs/tags/v0.3\n{SHA}\trefs/tags/v0.3^{{}}",  # annotated: the peeled line
    ],
)
def test_the_release_goes_ahead_when_the_tag_still_names_this_commit(
    tmp_path: Path, refs: str
) -> None:
    result, log = release_step(tmp_path, DIGEST, refs)
    assert result.returncode == 0, result.stderr
    assert log.exists()
    argv = (tmp_path / "git.log").read_text().split("\0")
    assert argv[0] == "ls-remote" and "refs/tags/v0.3" in argv and "refs/tags/v0.3^{}" in argv
    assert "tok3n" not in "".join(argv)  # the token is not in a command line


@pytest.mark.parametrize(
    "refs",
    [
        f"{OTHER}\trefs/tags/v0.3",  # a lightweight tag moved
        f"{SHA}\trefs/tags/v0.3\n{OTHER}\trefs/tags/v0.3^{{}}",  # annotated, peeled elsewhere
        f"{TAG_OBJECT}\trefs/tags/v0.3",  # an object that is not this commit
        f"{SHA}\trefs/tags/v0.3-rc1",  # another tag
        "",  # the tag is gone
    ],
)
def test_the_release_is_refused_when_the_tag_moved_or_is_gone(tmp_path: Path, refs: str) -> None:
    result, log = release_step(tmp_path, DIGEST, refs)
    assert result.returncode != 0
    assert not log.exists()


def test_the_release_is_refused_when_the_tag_cannot_be_read(tmp_path: Path) -> None:
    result, log = release_step(tmp_path, DIGEST, f"{SHA}\trefs/tags/v0.3", git_exit=128)
    assert result.returncode != 0
    assert not log.exists()


def existing_release_step(
    tmp_path: Path, body: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """The step before the push, with a stub `gh` that behaves as `body` says."""
    log = tmp_path / "gh.log"
    stub(tmp_path / "bin", "gh", f'printf "%s " "$@" > {log}\n{body}')
    [step] = [
        s for s in steps("image") if s.get("name") == "Refuse a tag that already has a release"
    ]
    assert list(steps("image")).index(step) < [s.get("id") for s in steps("image")].index("push")
    env = {"TAG": "v0.3", "REPOSITORY": "Owner/Dale", "GH_TOKEN": "tok3n"}
    return bash(step["run"], tmp_path, **env, PATH=f"{tmp_path / 'bin'}:/usr/bin:/bin"), log


def test_a_tag_without_a_release_may_be_pushed(tmp_path: Path) -> None:
    result, log = existing_release_step(tmp_path, "echo 'release not found' >&2; exit 1")
    assert result.returncode == 0, result.stderr
    assert log.read_text().split() == ["release", "view", "v0.3", "--repo", "Owner/Dale"]


@pytest.mark.parametrize(
    "body",
    [
        "echo 'title: v0.3'",  # the release exists: a re-run or a moved tag must not push again
        "echo 'HTTP 502: Bad Gateway' >&2; exit 1",  # unknown outcome: fail closed
        "exit 4",
        "exit 1",
    ],
)
def test_a_tag_with_a_release_or_an_unknown_answer_is_not_pushed(tmp_path: Path, body: str) -> None:
    result, _ = existing_release_step(tmp_path, body)
    assert result.returncode != 0


# The secret scan of the release (slice 18): ci.yml's gitleaks-action scans nothing on a tag push,
# so the report job runs the pinned gitleaks CLI over every commit, failing closed.
SCAN = "Scan the whole history for secrets"
MODES = ("git", "dir")
FLAGS = "--redact --no-banner --exit-code 1 ."


def scan_code() -> str:
    [step] = [s for s in steps("report") if s.get("name") == SCAN]
    return str(step["run"])


def test_the_report_job_scans_every_commit_for_secrets_before_the_release_check() -> None:
    names = [str(s.get("name", s.get("uses", s.get("run")))) for s in steps("report")]
    checkout = next(i for i, n in enumerate(names) if n.startswith("actions/checkout@"))
    check = next(i for i, n in enumerate(names) if "check_release.py" in n)
    assert checkout < names.index(SCAN) < check
    code = scan_code()
    keys = ("curl ", "sha256sum --check", "tar -xzf", '"$RUNNER_TEMP/gitleaks" git ')
    order = [code.index(key) for key in keys]
    assert order == sorted(order)
    scans = [f'"$RUNNER_TEMP/gitleaks" {mode} {FLAGS}' for mode in MODES]
    assert code.splitlines()[-2:] == scans  # every commit, then the tree; findings redacted
    assert "--log-opts" not in code and "|| " not in code and "set +e" not in code


def test_the_scanner_is_pinned_by_version_and_sha256_and_fetched_over_https_only() -> None:
    code = scan_code()
    assert re.search(r"^version=8\.30\.1$", code, re.MULTILINE)
    assert re.search(r"^sum=[0-9a-f]{64}$", code, re.MULTILINE)
    assert "--proto '=https'" in code and "--fail" in code
    assert "https://github.com/gitleaks/gitleaks/releases/download/v$version/" in code


def scan_run(
    tmp_path: Path, failing: str = "", pinned: bool = False, curl_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """The scan step with a stub `curl` that serves an archive holding a stub `gitleaks`, which
    fails in the `failing` mode; the pinned sum is swapped for the archive's own unless `pinned`."""
    log = tmp_path / "gitleaks.log"
    fake = tmp_path / "fake"
    stub(fake, "gitleaks", f'echo "$PWD $*" >> {log}\n[ "$1" != "{failing}" ]')
    archive = tmp_path / "gitleaks.tar.gz"
    subprocess.run(["tar", "-czf", str(archive), "-C", str(fake), "gitleaks"], check=True)
    curl = f'while [ "$1" != --output ]; do shift; done\ncp {archive} "$2"\nexit {curl_exit}'
    stub(tmp_path / "bin", "curl", curl)
    code = scan_code()
    if not pinned:
        sha = hashlib.sha256(archive.read_bytes()).hexdigest()
        code = re.sub(r"^sum=[0-9a-f]{64}$", f"sum={sha}", code, flags=re.MULTILINE)
    runner = tmp_path / "runner"
    runner.mkdir()
    env = {"RUNNER_TEMP": str(runner), "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin"}
    return bash(code, ROOT, **env), log


def test_a_clean_history_passes_the_scan_of_the_checked_out_repository(tmp_path: Path) -> None:
    result, log = scan_run(tmp_path)
    assert result.returncode == 0, result.stderr
    calls = [f"{ROOT} {mode} {FLAGS}" for mode in MODES]
    assert log.read_text().splitlines() == calls


@pytest.mark.parametrize("failing", MODES)
def test_a_finding_or_an_error_in_either_scan_fails_the_step(tmp_path: Path, failing: str) -> None:
    result, log = scan_run(tmp_path, failing=failing)
    assert result.returncode != 0
    assert len(log.read_text().splitlines()) == MODES.index(failing) + 1


@pytest.mark.parametrize(("pinned", "curl_exit"), [(True, 0), (False, 22)])
def test_an_archive_that_is_not_the_pinned_one_or_not_fetched_never_runs(
    tmp_path: Path, pinned: bool, curl_exit: int
) -> None:
    result, log = scan_run(tmp_path, pinned=pinned, curl_exit=curl_exit)
    assert result.returncode != 0 and not log.exists()
