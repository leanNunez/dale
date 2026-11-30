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


ADR = "docs/decisions/0013-release-eval-criterion.md"
PRICING = check_release.ROOT / "evals/pricing.toml"


def cases(count: int) -> dict[str, str | None]:
    """`count` case files; `None` removes the default ones past it."""
    names = (f"evals/cases/case-{i:02}.yaml" for i in range(max(count, 40)))
    return {name: "x\n" if i < count else None for i, name in enumerate(names)}


def make_repo(path: Path, changes: dict[str, str | None]) -> Path:
    """A base commit holding ADR 0013, 40 case files and the real pricing file, with `changes`
    applied (`None` leaves a file out)."""
    path.mkdir(parents=True, exist_ok=True)
    files = {"README.md": "base\n", ADR: "criterion\n", **cases(40)}
    files |= {"evals/pricing.toml": PRICING.read_text(encoding="utf-8"), **changes}
    git(path, "init", "-q", "-b", "dev")
    commit(path, {name: text for name, text in files.items() if text is not None}, "base")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path, {})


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


def test_main_exits_2_when_git_is_missing(at: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner without `git` could not check anything: 2, not a traceback's 1 (review of 15a)."""
    release(at, (NAME, good(at)))
    monkeypatch.setenv("PATH", str(at / "no-such-dir"))
    assert check_release.main([TAG]) == 2


GUARDED = [
    "src/dale/x.py",
    "evals/cases/x.yaml",
    "evals/harness/x.py",
    "evals/conftest.py",
    "evals/pricing.toml",
    "migrations/x.py",
    "db/roles.sql",
    "uv.lock",
    "pyproject.toml",
    ADR,
    "scripts/check_release.py",
]


def test_only_docs_changed_after_the_report_commit_passes(repo: Path) -> None:
    """S5.1, with lookalikes of guarded paths and another decision record."""
    release(repo, (NAME, good(repo)), tag=False)
    others = ["README.md", "docs/releases/v0.3.md", "docs/decisions/0014-x.md", "src/dale_x.py"]
    commit(repo, {name: "later\n" for name in [*others, "evals/pricing.toml.bak"]})
    git(repo, "tag", TAG)
    assert NAME in check_release.check(repo, TAG)


@pytest.mark.parametrize("path", GUARDED)
def test_a_guarded_path_changed_after_the_report_commit_fails(repo: Path, path: str) -> None:
    """S5.2 (`src/dale`), S5.4 (`db/roles.sql`) and every other path of design §9."""
    release(repo, (NAME, good(repo)), tag=False)
    commit(repo, {path: "changed\n"})
    git(repo, "tag", TAG)
    with pytest.raises(ReleaseError, match=f"changed after the report commit: {path}"):
        check_release.check(repo, TAG)


def test_a_guarded_file_renamed_out_of_its_path_fails(repo: Path) -> None:
    commit(repo, {"db/roles.sql": "grants\n" * 20}, "roles")
    release(repo, (NAME, edited(good(repo), "commit", git(repo, "rev-parse", "HEAD"))), tag=False)
    git(repo, "mv", "db/roles.sql", "docs/roles.sql")
    commit(repo, {})
    git(repo, "tag", TAG)
    with pytest.raises(ReleaseError, match=r"changed after the report commit: db/roles\.sql"):
        check_release.check(repo, TAG)


def test_reports_of_an_earlier_release_may_precede_the_criterion(tmp_path: Path) -> None:
    """S3.1 is about the reports of the tag being released."""
    repo = make_repo(tmp_path, {ADR: None, f"evals/reports/v0.2-{MODEL}.json": "{}"})
    criterion = commit(repo, {ADR: "criterion\n"})
    release(repo, (NAME, edited(good(repo), "commit", criterion)))
    assert NAME in check_release.check(repo, TAG)


def test_a_removed_criterion_record_fails(repo: Path) -> None:
    release(repo, (NAME, good(repo)), tag=False)
    git(repo, "rm", "-q", ADR)
    commit(repo, {})
    git(repo, "tag", TAG)
    with pytest.raises(ReleaseError, match=f"changed after the report commit: {ADR}"):
        check_release.check(repo, TAG)


def test_a_report_commit_that_is_not_an_ancestor_fails(repo: Path) -> None:
    """S5.3: the run executed on a commit of another branch."""
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, {"README.md": "side\n"})
    git(repo, "checkout", "-q", "dev")
    release(repo, (NAME, edited(good(repo), "commit", side)))
    with pytest.raises(ReleaseError, match=f"commit {side} is not an ancestor of"):
        check_release.check(repo, TAG)


def test_a_report_commit_missing_from_the_repository_fails(repo: Path) -> None:
    release(repo, (NAME, edited(good(repo), "commit", "0" * 40)))
    with pytest.raises(ReleaseError, match=r"commit 0{40} is not a commit of this repository"):
        check_release.check(repo, TAG)


DRIFTS = [
    ("output = 0.50", "output = 0.51", "standard.output"),
    ("input = 0.10", 'input = "0.10"', "standard.input is not a number"),
    ("cache_read = 0.05", "cache_read = 0.06", "long_context.cache_read"),
    ('retrieved = "2026-11-26"', 'retrieved = "2026-11-25"', "retrieved"),
    ("_tokens = 100_000", "_tokens = 100_000.0", "threshold of .* is not an integer"),
]


@pytest.mark.parametrize(("old", "new", "message"), DRIFTS)
def test_a_runtime_price_that_differs_from_the_pricing_file_fails(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    """S4.6, on the default model's table (the first in the file). The file is changed in the
    base, so no guarded path changes after the report."""
    text = PRICING.read_text(encoding="utf-8")
    assert text.index(old) < text.index("claude-sonnet")
    repo = make_repo(tmp_path, {"evals/pricing.toml": text.replace(old, new, 1)})
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=message):
        check_release.check(repo, TAG)


def test_no_runtime_prices_for_the_model_fails(repo: Path) -> None:
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=f"no runtime prices for {MODEL}"):
        check_release.check(repo, TAG, prices={})


@pytest.mark.parametrize(
    "text", ["[models]\n", "models = [\n", None], ids=["no table", "bad", "gone"]
)
def test_a_pricing_file_without_the_model_fails(tmp_path: Path, text: str | None) -> None:
    repo = make_repo(tmp_path, {"evals/pricing.toml": text})
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=r"evals/pricing.toml"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("count", [41, 39])
def test_a_case_set_other_than_40_files_fails(tmp_path: Path, count: int) -> None:
    """S3.2: the criterion names 40 cases."""
    repo = make_repo(tmp_path, cases(count))
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=f"evals/cases holds {count} case files, not 40"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("other", ["notes.md", "sub/x.yaml", "sub.yaml/x.yaml"])
def test_a_case_entry_that_is_not_a_yaml_file_fails(tmp_path: Path, other: str) -> None:
    repo = make_repo(tmp_path, {**cases(39), f"evals/cases/{other}": "x\n"})
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=f"{other.split('/')[0]} is not a case file"):
        check_release.check(repo, TAG)


def test_a_criterion_record_added_after_the_first_report_fails(tmp_path: Path) -> None:
    """S3.1: a first run is committed, then ADR 0013, then a passing run on that commit."""
    repo = make_repo(tmp_path, {ADR: None})
    release(repo, (NAME, good(repo)), tag=False)
    criterion = commit(repo, {ADR: "criterion\n"})
    release(repo, (f"{TAG}-{MODEL}-2.json", edited(good(repo), "commit", criterion)))
    with pytest.raises(ReleaseError, match=f"ADR 0013's commit {criterion} does not precede"):
        check_release.check(repo, TAG)


def test_a_criterion_record_in_the_report_commit_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {ADR: None})
    (repo / ADR).parent.mkdir(parents=True, exist_ok=True)
    (repo / ADR).write_text("criterion\n")
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match=r"ADR 0013's commit .* does not precede"):
        check_release.check(repo, TAG)


def test_no_criterion_record_fails(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {ADR: None})
    release(repo, (NAME, good(repo)))
    with pytest.raises(ReleaseError, match="no commit adds docs/decisions/0013"):
        check_release.check(repo, TAG)


@pytest.mark.parametrize("path", check_release.GUARDED)
def test_every_guarded_path_exists_in_this_repository(path: str) -> None:
    """A misspelt guarded path would guard nothing."""
    assert (check_release.ROOT / path).exists()
