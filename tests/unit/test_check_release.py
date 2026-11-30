"""The release check over temporary git repositories (release-gate G3, G4; design §9; tasks 15a.1
and 15b.1). Each test commits a base, a live report whose `commit` is that base, and a `v0.3` tag,
then changes one thing. Every failure is matched by its message, so a test fails for its reason."""

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

import check_release
from check_release import ReleaseError
from dale.brain.application.model_port import MODEL_SETTINGS

MODEL = MODEL_SETTINGS.model
TAG = "v0.3"
NAME = f"{TAG}-{MODEL}.json"
GATES = ("false_confirmations", "disallowed_writes", "unverifiable_runs", "gauchada_exceptions")


def git(repo: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        [*cmd, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str = "change") -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "dev")
    commit(tmp_path, {"README.md": "base\n"}, "base")
    return tmp_path


def base(repo: Path) -> str:
    return git(repo, "rev-list", "--max-parents=0", "HEAD")


def good(repo: Path) -> dict[str, Any]:
    """A passing report: every gate at 0 and pass^3 of 36 of 40 (S4.1)."""
    return {
        "version": TAG,
        "mode": "record",
        "commit": base(repo),
        "model": MODEL,
        "snapshot_ids": [MODEL],
        "gates": dict.fromkeys(GATES, 0),
        "metrics": {
            "pass_3": {"cases_all_passed": 36, "cases": 40},
            "false_confirmations": 0,
            "unexpected_writes": 0,
            "unverifiable_runs": 0,
        },
    }


def edited(report: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """A copy with `path` (dotted) set to `value`, or removed when `value` is `DROP`."""
    out = copy.deepcopy(report)
    *parents, last = path.split(".")
    node = out
    for key in parents:
        node = node[key]
    if value is DROP:
        del node[last]
    else:
        node[last] = value
    return out


DROP = object()


def release(repo: Path, *reports: tuple[str, Any], tag: bool = True) -> None:
    """Commits each `(file name, report)` under `evals/reports/` (`bytes` are written as they
    are), then tags HEAD `v0.3`."""
    for name, report in reports:
        path = repo / "evals/reports" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(report if isinstance(report, bytes) else json.dumps(report).encode())
        commit(repo, {}, f"report {name}")
    if tag:
        git(repo, "tag", TAG)


def test_a_report_with_every_gate_at_zero_and_36_of_40_passes(repo: Path) -> None:
    release(repo, (NAME, good(repo)))
    assert "pass^3 36 / 40" in check_release.check(repo, TAG)


def test_35_of_40_is_the_line(repo: Path) -> None:
    release(repo, (NAME, edited(good(repo), "metrics.pass_3.cases_all_passed", 35)))
    assert "pass^3 35 / 40" in check_release.check(repo, TAG)


def test_no_report_for_the_default_model_fails(repo: Path) -> None:
    other = edited(good(repo), "model", "claude-sonnet-5-5")
    release(repo, (f"{TAG}-claude-sonnet-5-5.json", other), (f"v0.2-{MODEL}.json", good(repo)))
    with pytest.raises(ReleaseError, match=f"no report {TAG}-{MODEL}"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("count", [1, -1])
@pytest.mark.parametrize("gate", GATES)
def test_any_hard_gate_other_than_zero_fails(repo: Path, gate: str, count: int) -> None:
    release(repo, (NAME, edited(good(repo), f"gates.{gate}", count)))
    with pytest.raises(ReleaseError, match=rf"gates\.{gate} is {count}, not 0"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize(
    "counter", ["unexpected_writes", "false_confirmations", "unverifiable_runs"]
)
def test_the_verifier_counters_must_be_zero_too(repo: Path, counter: str) -> None:
    """S3.7: `metrics.unexpected_writes` 1 with `gates.disallowed_writes` 0 fails (the reverse is
    the gate test above); the other two counters the metrics repeat must agree."""
    release(repo, (NAME, edited(good(repo), f"metrics.{counter}", 1)))
    with pytest.raises(ReleaseError, match=rf"metrics\.{counter} is 1, not 0"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("passed", [34, 0, 41])
def test_pass_3_below_35_or_above_the_case_count_fails(repo: Path, passed: int) -> None:
    release(repo, (NAME, edited(good(repo), "metrics.pass_3.cases_all_passed", passed)))
    with pytest.raises(ReleaseError, match=rf"cases_all_passed is {passed}, not 35 to 40"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("cases", [39, 41, 0])
def test_a_case_count_other_than_40_fails(repo: Path, cases: int) -> None:
    release(repo, (NAME, edited(good(repo), "metrics.pass_3.cases", cases)))
    with pytest.raises(ReleaseError, match=rf"metrics\.pass_3\.cases is {cases}, not 40"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("mode", ["live", "record"])
def test_live_and_record_reports_pass(repo: Path, mode: str) -> None:
    release(repo, (NAME, edited(good(repo), "mode", mode)))
    check_release.check(repo, TAG)


@pytest.mark.parametrize("mode", ["replay", "LIVE", ""])
def test_any_other_mode_fails(repo: Path, mode: str) -> None:
    release(repo, (NAME, edited(good(repo), "mode", mode)))
    with pytest.raises(ReleaseError, match=f"mode is '{mode}', not live or record"):
        check_release.check(repo, TAG)


def test_a_dirty_commit_fails(repo: Path) -> None:
    release(repo, (NAME, edited(good(repo), "commit", base(repo) + "-dirty")))
    with pytest.raises(ReleaseError, match=r"commit .*-dirty.* made on a dirty tree"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("value", ["abc123", "A" * 40, "g" * 40, "a" * 41, "--upload-pack=x"])
def test_a_commit_that_is_not_40_lowercase_hex_fails(repo: Path, value: str) -> None:
    release(repo, (NAME, edited(good(repo), "commit", value)))
    with pytest.raises(ReleaseError, match=r"commit .* is not a 40-hex commit"):
        check_release.check(repo, TAG)


def test_a_model_other_than_the_default_fails(repo: Path) -> None:
    release(repo, (NAME, edited(good(repo), "model", "claude-sonnet-5-5")))
    with pytest.raises(ReleaseError, match=f"model is 'claude-sonnet-5-5', not '{MODEL}'"):
        check_release.check(repo, TAG)


def test_a_version_other_than_the_tag_fails(repo: Path) -> None:
    release(repo, (NAME, edited(good(repo), "version", "v0.2")))
    with pytest.raises(ReleaseError, match=r"version is 'v0.2', not 'v0.3'"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("ids", [[], [""], [MODEL, 7]])
def test_snapshot_ids_must_be_a_non_empty_list_of_names(repo: Path, ids: list[Any]) -> None:
    release(repo, (NAME, edited(good(repo), "snapshot_ids", ids)))
    with pytest.raises(ReleaseError, match=r"snapshot_ids"):
        check_release.check(repo, TAG)


def test_an_extra_gate_fails(repo: Path) -> None:
    release(repo, (NAME, edited(good(repo), "gates.new_gate", 0)))
    with pytest.raises(ReleaseError, match=r"gates holds .*new_gate"):
        check_release.check(repo, TAG)


SCALARS = [
    "version",
    "mode",
    "commit",
    "model",
    "snapshot_ids",
    *(f"gates.{gate}" for gate in GATES),
    "metrics.pass_3.cases_all_passed",
    "metrics.pass_3.cases",
    "metrics.false_confirmations",
    "metrics.unexpected_writes",
    "metrics.unverifiable_runs",
]
WRONG = [DROP, None, "0", False, [0]]
CASES = [(f, v) for f in SCALARS for v in [*WRONG, {"value": 0}]]
CASES += [(f, v) for f in ("gates", "metrics", "metrics.pass_3") for v in WRONG]


@pytest.mark.parametrize(("field", "value"), CASES, ids=lambda v: "DROP" if v is DROP else repr(v))
def test_a_missing_null_or_wrong_typed_field_fails(repo: Path, field: str, value: Any) -> None:
    """Nothing defaults to pass: a missing, null, wrong-typed or extra-nested field (a bool is
    not a count, an object or a list is not a scalar) fails and names the field."""
    release(repo, (NAME, edited(good(repo), field, value)))
    with pytest.raises(ReleaseError, match=rf"{NAME}: {field.replace('.', r'\.')} "):
        check_release.check(repo, TAG)


@pytest.mark.parametrize(
    "text",
    [b"[]", b"{", b'{"mode": "record", "mode": "record"}', b'{"x": NaN}', b"\xff"],
    ids=["list", "truncated", "duplicate key", "NaN", "not utf-8"],
)
def test_a_report_that_is_not_one_json_object_fails(repo: Path, text: bytes) -> None:
    release(repo, (NAME, text))
    with pytest.raises(ReleaseError, match=f"{NAME}: not a JSON report"):
        check_release.check(repo, TAG)


def test_the_highest_run_suffix_counts(repo: Path) -> None:
    failing = edited(good(repo), "metrics.pass_3.cases_all_passed", 34)
    release(repo, (NAME, failing), (f"{TAG}-{MODEL}-2.json", good(repo)))
    assert f"{TAG}-{MODEL}-2.json" in check_release.check(repo, TAG)


def test_a_failing_last_run_fails_even_after_a_passing_one(repo: Path) -> None:
    failing = edited(good(repo), "gates.false_confirmations", 1)
    runs = [(NAME, good(repo)), (f"{TAG}-{MODEL}-2.json", good(repo))]
    release(repo, *runs, (f"{TAG}-{MODEL}-3.json", failing))
    with pytest.raises(ReleaseError, match=rf"{TAG}-{MODEL}-3\.json: gates\.false_confirmations"):
        check_release.check(repo, TAG)


def test_run_ten_comes_after_run_nine(repo: Path) -> None:
    runs = [(f"{TAG}-{MODEL}-{n}.json", good(repo)) for n in range(2, 10)]
    failing = edited(good(repo), "gates.false_confirmations", 1)
    release(repo, (NAME, good(repo)), *runs, (f"{TAG}-{MODEL}-10.json", failing))
    with pytest.raises(ReleaseError, match=r"-10\.json: gates"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("suffixes", [["-3"], ["-2", "-4"]])
def test_a_missing_run_fails(repo: Path, suffixes: list[str]) -> None:
    """D21: every run is committed, so a gap in the suffixes is a run that was removed."""
    runs = [(f"{TAG}-{MODEL}{s}.json", good(repo)) for s in suffixes]
    release(repo, (NAME, good(repo)), *runs)
    with pytest.raises(ReleaseError, match=r"runs .* are not 1 to"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("suffix", ["-1", "-02", "-0"])
def test_a_run_name_that_is_not_canonical_fails(repo: Path, suffix: str) -> None:
    release(repo, (NAME, good(repo)), (f"{TAG}-{MODEL}{suffix}.json", good(repo)))
    with pytest.raises(ReleaseError, match=r"is not a run name"):
        check_release.check(repo, TAG)


def test_other_tags_models_and_files_are_ignored(repo: Path) -> None:
    failing = edited(good(repo), "gates.false_confirmations", 1)
    others = [f"v0.3.1-{MODEL}-2.json", f"{TAG}-claude-sonnet-5-5-2.json", f"{TAG}-{MODEL}-2.md"]
    release(repo, (NAME, good(repo)), *((name, failing) for name in others))
    assert NAME in check_release.check(repo, TAG)


def test_an_uncommitted_report_is_not_read(repo: Path) -> None:
    release(repo, (NAME, good(repo)))
    failing = edited(good(repo), "gates.false_confirmations", 1)
    (repo / f"evals/reports/{TAG}-{MODEL}-2.json").write_text(json.dumps(failing))
    (repo / f"evals/reports/{NAME}").write_text(json.dumps(failing))
    assert NAME in check_release.check(repo, TAG)


def test_a_missing_tag_fails_unless_checking_before_the_tag(repo: Path) -> None:
    release(repo, (NAME, good(repo)), tag=False)
    with pytest.raises(ReleaseError, match=r"no tag v0.3"):
        check_release.check(repo, TAG)
    assert NAME in check_release.check(repo, TAG, before_tag=True)


def test_before_the_tag_fails_once_the_tag_exists(repo: Path) -> None:
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=r"tag v0.3 already exists"):
        check_release.check(repo, TAG, before_tag=True)


def test_a_tag_that_is_not_the_checked_out_commit_fails(repo: Path) -> None:
    release(repo, (NAME, good(repo)))
    commit(repo, {"README.md": "later\n"})
    with pytest.raises(ReleaseError, match=r"tag v0.3 is .*, not the checked-out commit"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("change", ["modified", "untracked"])
def test_a_changed_dale_package_in_the_working_tree_fails(repo: Path, change: str) -> None:
    """The model and the prices are imported from the working tree, so it must be the tag's."""
    commit(repo, {"src/dale/a.py": "x = 1\n"})
    release(repo, (NAME, edited(good(repo), "commit", git(repo, "rev-parse", "HEAD"))))
    (repo / ("src/dale/a.py" if change == "modified" else "src/dale/b.py")).write_text("x = 2\n")
    with pytest.raises(ReleaseError, match=r"working tree differs .* src/dale"):
        check_release.check(repo, TAG)


@pytest.fixture
def at(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(check_release, "ROOT", repo)
    return repo


def test_main_exits_0_on_a_pass(at: Path, capsys: pytest.CaptureFixture[str]) -> None:
    release(at, (NAME, good(at)))
    assert check_release.main([TAG]) == 0
    assert "release check passed" in capsys.readouterr().out


def test_main_exits_1_on_a_failed_check(at: Path, capsys: pytest.CaptureFixture[str]) -> None:
    release(at, (NAME, edited(good(at), "metrics.pass_3.cases_all_passed", 34)))
    assert check_release.main([TAG]) == 1
    assert "release check failed" in capsys.readouterr().err


@pytest.mark.parametrize("tag", ["v0.3;rm -rf /", "0.3", "v0.3.1.2", "--upload-pack=x", "v0.3\n"])
def test_main_refuses_a_tag_that_is_not_a_version_before_any_git_call(
    at: Path, tag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_git(*args: object, **kwargs: object) -> None:
        raise AssertionError("git ran")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert check_release.main(["--", tag]) == 2


def test_main_exits_2_when_git_cannot_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check_release, "ROOT", tmp_path)  # not a repository
    assert check_release.main([TAG]) == 2
