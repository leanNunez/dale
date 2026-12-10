"""The keep-alive and dead-man workflow (demo-operations O6 S6.4, log D208, task H5). The YAML is
parsed and its one shell step runs against a stub `curl`, so a check counts only if it would fail
the run. No real network and no real wait: the deadline and the pause are injected."""

import json
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "keepalive.yml"
TEXT = WORKFLOW.read_text()
DOC: dict[Any, Any] = yaml.safe_load(TEXT)
JOBS: dict[str, Any] = DOC["jobs"]
URL = "https://dale-demo.onrender.com"
ENVELOPE = '{"conversation_id":null,"seq":0,"events":[],"pending_proposal_id":null,"error":null}'
WAKE = "<!doctype html><title>Service waking up</title>"


def test_the_triggers_are_a_six_hour_schedule_and_a_manual_run_only() -> None:
    """PyYAML reads the `on` key as True."""
    assert set(DOC) == {"name", True, "permissions", "defaults", "jobs"}
    assert set(DOC[True]) == {"schedule", "workflow_dispatch"}
    [entry] = DOC[True]["schedule"]
    minute, hour, *rest = entry["cron"].split()
    assert minute.isdigit() and hour == "*/6" and rest == ["*", "*", "*"]
    assert DOC[True]["workflow_dispatch"] in (None, {})
    for banned in ("pull_request", "push", "workflow_run", "workflow_call"):
        assert banned not in DOC[True]


def test_the_workflow_holds_no_permission_action_checkout_or_secret() -> None:
    assert DOC["permissions"] == {}
    assert DOC["defaults"] == {"run": {"shell": "bash"}}  # -eo pipefail
    for job in JOBS.values():
        assert "permissions" not in job or job["permissions"] == {}
        assert "services" not in job and "container" not in job
        for step in job["steps"]:
            assert "uses" not in step
    for word in ("uses:", "checkout", "secrets", "github.token", "ssh", "anthropic", "claude"):
        assert word not in TEXT.lower(), word
    assert "continue-on-error" not in TEXT and "|| true" not in TEXT and "set +e" not in TEXT


def test_the_job_is_skipped_until_the_url_is_set_and_takes_it_through_env() -> None:
    [job] = JOBS.values()
    assert job["if"] == "vars.DALE_DEMO_URL != ''"
    assert 0 < job["timeout-minutes"] <= 10
    [step] = job["steps"]
    assert {**job.get("env", {}), **step.get("env", {})} == {
        "DALE_DEMO_URL": "${{ vars.DALE_DEMO_URL }}"
    }
    assert "${{" not in step["run"]
    assert "$DALE_DEMO_URL" in step["run"]


def stub_curl(tmp_path: Path, answers: list[tuple[int, str]]) -> dict[str, str]:
    """A `curl` that logs its arguments and plays the answers in order, the last one again and
    again; an answer of status 0 is a transport failure (curl exit 7)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for n, (code, body) in enumerate(answers):
        (tmp_path / f"body{n}").write_text(body)
        (tmp_path / f"code{n}").write_text(str(code))
    stub = bin_dir / "curl"
    stub.write_text(
        f"""#!/bin/bash
dir={tmp_path}
n=$(cat "$dir/count" 2>/dev/null || echo 0)
echo $((n + 1)) > "$dir/count"
args="$*"
printf '%s\\n' "${{args//$'\\n'/ }}" >> "$dir/calls"
last={len(answers) - 1}
i=$(( n > last ? last : n ))
code=$(cat "$dir/code$i")
[ "$code" = 0 ] && exit 7
cat "$dir/body$i"
while [ "$#" -gt 0 ]; do
  [ "$1" = -w ] && printf '%s' "${{2//%\\{{http_code\\}}/$code}}"
  shift
done
"""
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)}


def run_step(
    tmp_path: Path, url: str, answers: list[tuple[int, str]], wait: str = "1"
) -> subprocess.CompletedProcess[str]:
    env = stub_curl(tmp_path, answers)
    code = str(JOBS["keepalive"]["steps"][0]["run"])
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", code],
        cwd=tmp_path,
        env={
            **env,
            "DALE_DEMO_URL": url,
            "DALE_KEEPALIVE_WAIT": wait,
            "DALE_KEEPALIVE_PAUSE": "0.1",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls"
    return log.read_text().splitlines() if log.exists() else []


def test_a_200_with_the_envelope_passes_on_the_first_call(tmp_path: Path) -> None:
    result = run_step(tmp_path, URL, [(200, ENVELOPE)])
    assert result.returncode == 0, result.stderr
    assert len(calls(tmp_path)) == 1


def test_a_wake_page_then_the_envelope_passes(tmp_path: Path) -> None:
    answers = [(0, ""), (503, WAKE), (200, WAKE), (200, ENVELOPE)]
    result = run_step(tmp_path, URL, answers, wait="10")
    assert result.returncode == 0, result.stderr
    assert len(calls(tmp_path)) == 4


@pytest.mark.parametrize(
    "answer",
    [
        (0, ""),
        (503, WAKE),
        (200, WAKE),
        (200, ""),
        (200, "[]"),
        (200, '{"error":{"code":"rules_unavailable"},"seq":0,"events":[]}'),
        (503, ENVELOPE),
        (204, ENVELOPE),
        (301, ENVELOPE),
    ],
)
def test_no_envelope_within_the_deadline_fails(tmp_path: Path, answer: tuple[int, str]) -> None:
    started = time.monotonic()
    result = run_step(tmp_path, URL, [answer])
    assert result.returncode == 1
    assert len(calls(tmp_path)) >= 2  # it retried until the deadline
    assert time.monotonic() - started < 10  # the deadline was the injected one
    assert "::error::" in result.stdout + result.stderr


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://dale-demo.onrender.com",
        "https://dale-demo.onrender.com/",
        "https://dale-demo.onrender.com/health",
        "https://dale-demo.onrender.com?x=1",
        "https://dale-demo.onrender.com#x",
        "https://dale-demo.onrender.com:8443",
        "https://user@dale-demo.onrender.com",
        "https://dale-demo.onrender.com ",
        " https://dale-demo.onrender.com",
        "https://dale-demo.onrender.com\n",
        "https://localhost",
        "https://127.0.0.1",
        "https://DALE.example.com",
        "dale-demo.onrender.com",
        "ftp://dale-demo.onrender.com",
        "https://-a.example.com",
        "https://a..example.com",
        "https://$(touch pwned).example.com",
        "https://a.example.com;touch pwned",
        "https://a.example.com`touch pwned`",
        "https://a.example.com|touch pwned",
        "https://a.example.com\ntouch pwned",
        "https://a.example.com' --config /etc/passwd '",
    ],
)
def test_a_url_that_is_not_https_host_alone_is_refused_before_any_call(
    tmp_path: Path, url: str
) -> None:
    result = run_step(tmp_path, url, [(200, ENVELOPE)])
    assert result.returncode == 1
    assert calls(tmp_path) == []
    assert not (tmp_path / "pwned").exists()
    assert "::error::" in result.stdout + result.stderr
    assert url.strip() == "" or url.strip() not in result.stdout + result.stderr  # never echoed


def test_the_only_request_is_a_plain_get_of_health_with_no_credential(tmp_path: Path) -> None:
    result = run_step(tmp_path, URL, [(200, ENVELOPE)])
    assert result.returncode == 0, result.stderr
    [call] = calls(tmp_path)
    words = call.split()
    assert words[-1] == f"{URL}/health" or call.endswith(f"{URL}/health")
    assert call.count("https://") == 1
    for flag in ("-X", "--request", "-d", "--data", "-F", "-H", "--header", "-u", "-b", "-K"):
        assert flag not in words, flag
    assert not re.search(r"(?i)token|authorization|cookie|key", call)
    for hardening in ("-q", "--noproxy", "--proto", "--max-time"):
        assert hardening in words, hardening
    assert "-L" not in words and "--location" not in words  # a redirect is not an answer
    assert json.loads(ENVELOPE)  # the stub's envelope is the one the host sends
