"""`scripts/scan_image.sh` over fixture filesystems (release-gate G6 S6.2; design §9; task 15c.3):
the release scans the exported image filesystem for an Anthropic key value, any `.env*` file and
any `dale-export-*` file. Key names are not matched, since the SDK's own source names `api_key`."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scan_image.sh"
# Spelled in pieces: the repository's own key guard and gitleaks read this file.
KEY = "sk-" + "ant-" + "api03-" + "Ab1_-" * 8
SDK_SOURCE = b"def f(api_" + b"key=None): 1\n"  # a key name, which is allowed


def scan(*args: str, path: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PATH": path} if path else None
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )


def rootfs(tmp_path: Path, files: dict[str, bytes]) -> Path:
    """A clean image-like tree plus `files`."""
    root = tmp_path / "rootfs"
    clean = {
        "app/.venv/lib/python3.13/site-packages/anthropic/_client.py": SDK_SOURCE,
        "app/page/index.html": b"<!doctype html><p>Dale</p>\n",
        "app/db/roles.sql": b"CREATE ROLE dale_app;\n",
        "etc/environment": b"PATH=/usr/bin\n",
        "app/docs.txt": b"keys look like sk-ant-... and are never stored here\n",
    }
    for name, data in {**clean, **files}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def test_a_clean_tree_passes(tmp_path: Path) -> None:
    result = scan(str(rootfs(tmp_path, {})))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "name",
    [
        "app/.venv/lib/python3.13/site-packages/dale/settings.py",
        "app/.venv/lib/python3.13/site-packages/dale/__pycache__/settings.cpython-313.pyc",
        "root/.bash_history",
        "app/page/assets/index-abc.js",
    ],
)
def test_a_key_value_fails_and_only_the_file_name_is_printed(tmp_path: Path, name: str) -> None:
    data = b"\x00\x01binary\x00" + KEY.encode() + b"\x00tail"
    result = scan(str(rootfs(tmp_path, {name: data})))
    assert result.returncode == 1
    assert str(tmp_path / "rootfs" / name) in result.stdout.splitlines()
    assert KEY not in result.stdout + result.stderr  # never echo the value


def test_the_key_pattern_needs_twenty_characters_after_the_prefix(tmp_path: Path) -> None:
    short = "sk-" + "ant-" + "a" * 19
    assert scan(str(rootfs(tmp_path, {"app/a.txt": short.encode()}))).returncode == 0
    full = rootfs(tmp_path, {"app/a.txt": (short + "b").encode()})
    assert scan(str(full)).returncode == 1


@pytest.mark.parametrize(
    "name",
    [
        ".env",
        "app/.env",
        "app/src/.env.production",
        "root/.envrc",
        "app/.env.d/x",
        "app/app.env",  # an env file named by its suffix
        "etc/dale/prod.env",
    ],
)
def test_an_env_file_fails(tmp_path: Path, name: str) -> None:
    result = scan(str(rootfs(tmp_path, {name: b"X=1\n"})))
    assert result.returncode == 1
    assert any(line.endswith(name.split("/x")[0]) for line in result.stdout.splitlines())


def test_a_name_that_only_contains_env_is_not_an_env_file(tmp_path: Path) -> None:
    files = {"app/environment.py": b"x = 1\n", "app/venv/x": b"", "app/envs.txt": b"x\n"}
    assert scan(str(rootfs(tmp_path, files))).returncode == 0


@pytest.mark.parametrize(
    "name", ["tmp/dale-export-2026-11-30.jsonl", "app/dale-export-1.json", "var/dale-export-x"]
)
def test_a_transcript_export_fails(tmp_path: Path, name: str) -> None:
    result = scan(str(rootfs(tmp_path, {name: b'{"turn": 1}\n'})))
    assert result.returncode == 1
    assert str(tmp_path / "rootfs" / name) in result.stdout.splitlines()


def test_every_finding_is_listed(tmp_path: Path) -> None:
    files = {".env": b"", "a/dale-export-1.jsonl": b"", "b/k.py": KEY.encode()}
    result = scan(str(rootfs(tmp_path, files)))
    assert result.returncode == 1
    assert len(result.stdout.splitlines()) == 3


@pytest.mark.parametrize(
    "args", [[], ["{root}", "{root}"], ["/no/such/dir"], ["{root}/app/db/roles.sql"]]
)
def test_without_one_directory_it_cannot_run(tmp_path: Path, args: list[str]) -> None:
    root = rootfs(tmp_path, {})
    assert scan(*(arg.format(root=root) for arg in args)).returncode == 2


def test_a_file_it_cannot_read_fails_closed(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    root = rootfs(tmp_path, {"app/secret.bin": b"x"})
    (root / "app/secret.bin").chmod(0)
    assert scan(str(root)).returncode == 2


def test_a_fifo_does_not_hang_the_scan(tmp_path: Path) -> None:
    root = rootfs(tmp_path, {})
    os.mkfifo(root / "app/pipe")
    assert scan(str(root)).returncode == 0


# The image config (`docker image inspect`: ENV, LABEL) and its history (`docker history
# --no-trunc`: ARG defaults and every RUN line) hold what the filesystem does not.
def docker(tmp_path: Path, inspect: str, history: str, code: int = 0) -> str:
    """A `PATH` with a stub `docker` that answers both commands; exit `code` for either."""
    (tmp_path / "inspect").write_text(inspect)
    (tmp_path / "history").write_text(history)
    log = tmp_path / "docker.log"
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(
        f"""#!/bin/bash
echo "$*" >> {log}
case "$1 $2" in
  "image inspect") cat {tmp_path}/inspect ;;
  "history --no-trunc") cat {tmp_path}/history ;;
  *) exit 64 ;;
esac
exit {code}
"""
    )
    stub.chmod(0o755)
    return f"{stub.parent}:{os.environ['PATH']}"


CLEAN_CONFIG = '[{"Config": {"Env": ["PATH=/app/.venv/bin"], "Labels": {"a": "b"}}}]'
CLEAN_HISTORY = "RUN /bin/sh -c uv sync --locked # buildkit\nARG VERSION=1"


def test_a_clean_image_config_and_history_pass(tmp_path: Path) -> None:
    path = docker(tmp_path, CLEAN_CONFIG, CLEAN_HISTORY)
    result = scan("--config", "ghcr.io/o/d:v1", path=path)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = (tmp_path / "docker.log").read_text().splitlines()
    assert calls == ["image inspect ghcr.io/o/d:v1", "history --no-trunc ghcr.io/o/d:v1"]


@pytest.mark.parametrize(
    ("inspect", "history", "where"),
    [
        (f'[{{"Config": {{"Env": ["K={KEY}"]}}}}]', CLEAN_HISTORY, "image inspect"),  # ENV
        (
            f'[{{"Config": {{"Labels": {{"k": "{KEY}"}}}}}}]',
            CLEAN_HISTORY,
            "image inspect",
        ),  # LABEL
        (CLEAN_CONFIG, f"ARG K={KEY}\nRUN true", "history --no-trunc"),  # ARG default
        (CLEAN_CONFIG, f"ENV K={KEY}", "history --no-trunc"),
    ],
)
def test_a_key_in_the_config_or_history_fails_and_is_never_printed(
    tmp_path: Path, inspect: str, history: str, where: str
) -> None:
    result = scan("--config", "img:v1", path=docker(tmp_path, inspect, history))
    assert result.returncode == 1
    assert f"docker {where}" in result.stdout.splitlines()
    assert KEY not in result.stdout + result.stderr


def test_the_config_key_pattern_needs_twenty_characters(tmp_path: Path) -> None:
    short = "sk-" + "ant-" + "a" * 19
    assert scan("--config", "i", path=docker(tmp_path, short, CLEAN_HISTORY)).returncode == 0
    assert scan("--config", "i", path=docker(tmp_path, short + "b", CLEAN_HISTORY)).returncode == 1


@pytest.mark.parametrize(
    ("inspect", "history", "code"),
    [
        (CLEAN_CONFIG, CLEAN_HISTORY, 1),  # docker failed, whatever it printed
        ("", CLEAN_HISTORY, 0),  # nothing came back: that is no scan
        (CLEAN_CONFIG, "", 0),
    ],
)
def test_a_config_that_could_not_be_read_fails_closed(
    tmp_path: Path, inspect: str, history: str, code: int
) -> None:
    result = scan("--config", "img:v1", path=docker(tmp_path, inspect, history, code))
    assert result.returncode == 2


@pytest.mark.parametrize(
    "args", [["--config"], ["--config", "a", "b"], ["--config", ""], ["--x", "i"]]
)
def test_config_mode_needs_exactly_one_image_name(tmp_path: Path, args: list[str]) -> None:
    assert scan(*args, path=docker(tmp_path, CLEAN_CONFIG, CLEAN_HISTORY)).returncode == 2
