import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_no_api_key.sh"


def guard(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), str(root)], capture_output=True, text=True)


def run(root: Path, *files: tuple[str, str]) -> subprocess.CompletedProcess[str]:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    for name, text in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    subprocess.run(["git", "add", "-f", "."], cwd=root, check=True)
    return guard(root)


def test_clean_tree_passes(tmp_path: Path) -> None:
    files = [
        ("src/ok.py", "client = Anthropic()\n"),
        ("a.yml", "run: pytest\n"),
        ("src/t.py", "import secrets\ntoken = secrets.token_hex(8)\n"),
        ("b.yml", "env:\n  T: ${{ secrets.GITHUB_TOKEN }}\n  U: ${{ github.token }}\n"),
    ]
    assert run(tmp_path, *files).returncode == 0


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("src/a.py", 'key = os.environ["ANTHROPIC_API_KEY"]\n'),
        ("src/a.py", "api_key = k\n"),
        ("src/a.py", 'client = Anthropic(**{"api_key": k})\n'),
        ("src/a.py", "token = os.environ['ANTHROPIC_AUTH_TOKEN']\n"),
        ("src/a.py", 'setattr(client, "api_key", k)\n'),
        ("src/a.py", "key = os.environ['anthropic_api_key']\n"),
        ("tests/test_a.py", "key = os.environ['ANTHROPIC_API_KEY']\n"),
        ("scripts/a.sh", "export ANTHROPIC_API_KEY=x\n"),
        ("evals/recordings/c/run-1.jsonl", '{"headers": {"api_key": "x"}}\n'),  # recordings
        (".github/workflows/ci.yml", "env:\n  K: ${{ secrets.ANTHROPIC_API_KEY }}\n"),
        ("tests/test_db.py", "from pytest_socket import enable_socket\n"),
        ("Dockerfile", "ENV ANTHROPIC_API_KEY=x\n"),
        ("docker/Dockerfile", "ARG ANTHROPIC_AUTH_TOKEN=x\n"),
        ("deploy/Caddyfile", "header X-Key {$ANTHROPIC_API_KEY}\n"),
        (".env", "ANTHROPIC_API_KEY=x\n"),
        (".env.example", "ANTHROPIC_API_KEY=\n"),
        ("deploy/.env.local", "api_key=x\n"),
        (".dockerignore", "ANTHROPIC_API_KEY\n"),
        ("deploy/dale-deploy", "export ANTHROPIC_API_KEY=x\n"),
        ("deploy/server/dale-deploy", "token=$secrets.anthropic\n"),
    ],
)
def test_bypasses_fail_and_only_the_file_name_is_printed(
    tmp_path: Path, name: str, text: str
) -> None:
    result = run(tmp_path, (name, text))
    assert result.returncode == 1
    assert name in result.stdout.splitlines()
    assert text.strip() not in result.stdout + result.stderr  # never echo the matching line


def test_this_repository_passes_its_own_guard() -> None:
    assert guard(SCRIPT.parents[1]).returncode == 0


def test_openspec_and_the_guards_own_files_are_not_scanned(tmp_path: Path) -> None:
    files = [
        ("openspec/notes.json", '{"api_key": 1}\n'),
        ("scripts/check_no_api_key.sh", "ANTHROPIC_API_KEY\n"),
        ("tests/unit/test_no_api_key_script.py", "enable_socket\n"),
    ]
    assert run(tmp_path, *files).returncode == 0


def test_markdown_is_not_read_even_under_deploy(tmp_path: Path) -> None:
    files = [
        ("docs/runbook.md", "ANTHROPIC_API_KEY=x\n"),
        ("deploy/README.md", "ANTHROPIC_API_KEY=x\n"),
        ("deploy/Caddyfile", "reverse_proxy 127.0.0.1:8000\n"),
        ("Dockerfile", "ENV PATH=/app/.venv/bin:$PATH\n"),
    ]
    assert run(tmp_path, *files).returncode == 0


def test_unreadable_file_is_an_error_not_a_pass(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "gone.py").symlink_to(tmp_path / "missing.py")  # tracked, unreadable
    assert run(tmp_path).returncode == 2


RELEASE = SCRIPT.parents[1] / ".github" / "workflows" / "release.yml"


@pytest.mark.parametrize(
    "line",
    [
        "K: ${{ secrets.ANTHROPIC_KEY }}",
        "K: ${{ secrets['ANTHROPIC_KEY'] }}",
        'K: ${{ secrets[ "anthropic-demo" ] }}',
        "K: ${{ secrets.CLAUDE_API_KEY }}",
        # The words in any position of the name, in either syntax.
        "K: ${{ secrets.DALE_ANTHROPIC_KEY }}",
        "K: ${{ secrets.CLAUDE_KEY }}",
        "K: ${{ secrets.MY_API_KEY }}",
        "K: ${{ secrets.MY_API_KEY_PROD }}",
        "K: ${{ secrets['X_API_KEY_2'] }}",
        "K: ${{ secrets.my-api-key }}",
        "K: ${{ secrets['DALE_ANTHROPIC_KEY'] }}",
        'K: ${{ secrets["X_CLAUDE"] }}',
        "K: ${{ secrets['X-API-KEY'] }}",
        # The whole secret store at once.
        "K: ${{ toJSON(secrets) }}",
        "K: ${{ tojson( secrets ) }}",
    ],
)
def test_a_release_workflow_naming_an_anthropic_key_secret_fails(tmp_path: Path, line: str) -> None:
    """S7.1, with the real release workflow as the fixture: it passes as committed and fails
    once a step's env names an Anthropic key secret, in either expression syntax."""
    name = ".github/workflows/release.yml"
    assert run(tmp_path, (name, RELEASE.read_text())).returncode == 0
    (tmp_path / name).write_text(RELEASE.read_text() + f"        env:\n          {line}\n")
    result = guard(tmp_path)
    assert result.returncode == 1
    assert result.stdout.splitlines() == [name]
