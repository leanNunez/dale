"""Release check (release-gate G3, G4; design §9; ADR 0013): the committed live report of the
default model meets the pre-registered criterion.

    uv run python scripts/check_release.py v0.3 [--before-tag]

It checks the checked-out commit, which must be the one tag `v0.3` names (with `--before-tag`, a
local run before tagging: the tag must not exist yet). The model and the runtime prices are
imported from the working tree, so `src/dale` must be clean there.

The report is read from that commit's tree, never from the working tree: among
`evals/reports/<tag>-<model>.json`, `-2.json`, `-3.json`, ... the run with the highest suffix
counts, and the runs must be 1 to n with none missing (every run is committed, log D21). Every
field the criterion reads is checked, and nothing defaults to pass: a missing, null or
wrong-typed field fails. The report passes only with `version` equal to the tag, `mode` `live` or
`record` (never `replay`), `commit` a clean 40-hex commit, `model` equal to `MODEL_SETTINGS.model`,
non-empty `snapshot_ids`, the four `gates` (and no other) at 0, the counters the metrics repeat
(`false_confirmations`, `unexpected_writes`, `unverifiable_runs`) at 0, `metrics.pass_3.cases`
equal to 40 and `metrics.pass_3.cases_all_passed` from 35 to 40.

Git runs with a fixed argv and no shell, in the repository root taken from this file; the tag is
checked against `TAG` before any git call, a commit read from a report against `COMMIT`, and `--`
comes before every path.

Exit codes: 0 the release passes; 1 a check failed (the release must not ship); 2 the check could
not run (a tag that is not a version name, or a git error).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

from dale.brain.application.model_port import MODEL_SETTINGS

ROOT = Path(__file__).resolve().parents[1]
TAG = re.compile(r"v[0-9]+(?:\.[0-9]+){1,2}")
COMMIT = re.compile(r"[0-9a-f]{40}")
REPORTS = "evals/reports"
MODES = ("live", "record")
GATES = ("false_confirmations", "disallowed_writes", "unverifiable_runs", "gauchada_exceptions")
REPEATED = ("false_confirmations", "unexpected_writes", "unverifiable_runs")
CASES = 40  # ADR 0013: the criterion holds only for a set of exactly 40 cases
MIN_PASS_3 = 35  # ADR 0013: at least 35 of the 40 cases pass all three runs


class ReleaseError(Exception):
    """A check failed: the release must not ship."""


class GitError(Exception):
    """Git could not answer, so nothing was checked."""


def git(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "--literal-pathspecs", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if result.returncode not in ok:
        raise GitError(f"git {args[0]} failed ({result.returncode}): {result.stderr.strip()}")
    return result


def target(root: Path, tag: str, before_tag: bool) -> str:
    """The commit to check: HEAD, which the tag must name (or, before tagging, no tag yet)."""
    head = git(root, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
    found = git(root, "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", ok=(0, 1))
    tagged = found.stdout.strip() if found.returncode == 0 else None
    if before_tag and tagged:
        raise ReleaseError(f"tag {tag} already exists: check it without --before-tag")
    if not before_tag and tagged is None:
        raise ReleaseError(f"no tag {tag} (use --before-tag to check HEAD before tagging)")
    if tagged and tagged != head:
        raise ReleaseError(f"tag {tag} is {tagged}, not the checked-out commit {head}")
    status = ["status", "--porcelain", "--untracked-files=all", "--", "src/dale"]
    if git(root, *status).stdout.strip():
        raise ReleaseError("the working tree differs from HEAD under src/dale")
    return head


def latest_run(root: Path, rev: str, tag: str, model: str) -> str:
    """The name of the run with the highest suffix; runs must be 1 to n."""
    listing = git(root, "ls-tree", "-z", "--name-only", rev, "--", f"{REPORTS}/").stdout
    pattern = re.compile(rf"{re.escape(tag)}-{re.escape(model)}(?:-([0-9]+))?\.json")
    runs: dict[int, str] = {}
    for path in filter(None, listing.split("\0")):
        name = path.removeprefix(f"{REPORTS}/")
        if not (match := pattern.fullmatch(name)):
            continue
        suffix = match.group(1)
        if suffix is not None and (suffix != str(int(suffix)) or int(suffix) < 2):
            raise ReleaseError(f"{name} is not a run name (runs are -2, -3, ... after the first)")
        runs[int(suffix or 1)] = name
    if not runs:
        raise ReleaseError(f"no report {tag}-{model}.json under {REPORTS} at {rev}")
    if sorted(runs) != list(range(1, len(runs) + 1)):
        raise ReleaseError(
            f"runs {sorted(runs)} of {tag}-{model} are not 1 to {max(runs)}: one is gone"
        )
    return runs[max(runs)]


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("a key appears twice")
    return dict(pairs)


def _no_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not a number")


def load(name: str, text: str) -> dict[str, Any]:
    try:
        report = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except ValueError as error:  # JSONDecodeError and the hooks
        raise ReleaseError(f"{name}: not a JSON report ({error})") from None
    if not isinstance(report, dict):
        raise ReleaseError(f"{name}: not a JSON report (not an object)")
    return report


class Report:
    """Typed reads of one report; each failure names the report and the field."""

    def __init__(self, name: str, data: dict[str, Any]) -> None:
        self.name, self.data = name, data

    def fail(self, field: str, problem: str) -> NoReturn:
        raise ReleaseError(f"{self.name}: {field} {problem}")

    def get(self, field: str) -> object:
        node: object = self.data
        walked: list[str] = []
        for key in field.split("."):
            if not isinstance(node, dict):
                self.fail(".".join(walked), "is not an object")
            walked.append(key)
            if key not in node:
                self.fail(".".join(walked), "is missing")
            node = node[key]
        if node is None:
            self.fail(field, "is null")
        return node

    def text(self, field: str) -> str:
        value = self.get(field)
        if type(value) is not str:
            self.fail(field, "is not a string")
        return value

    def count(self, field: str) -> int:
        value = self.get(field)
        if type(value) is not int:  # a bool is not a count
            self.fail(field, "is not an integer")
        return value

    def zero(self, field: str) -> None:
        if (value := self.count(field)) != 0:
            self.fail(field, f"is {value}, not 0")

    def equal(self, field: str, want: str) -> None:
        if (value := self.text(field)) != want:
            self.fail(field, f"is {value!r}, not {want!r}")


def check_report(report: Report, tag: str, model: str) -> tuple[str, int]:
    """The commit the run executed on and its pass^3, or `ReleaseError`."""
    report.equal("version", tag)
    if (mode := report.text("mode")) not in MODES:
        report.fail("mode", f"is {mode!r}, not live or record (a replay shows nothing live)")
    commit = report.text("commit")
    if commit.endswith("-dirty"):
        report.fail("commit", f"{commit!r} was made on a dirty tree")
    if not COMMIT.fullmatch(commit):
        report.fail("commit", f"{commit!r} is not a 40-hex commit")
    report.equal("model", model)
    ids = report.get("snapshot_ids")
    if type(ids) is not list or not ids or any(type(i) is not str or not i for i in ids):
        report.fail("snapshot_ids", "is not a non-empty list of model ids")
    gates = report.get("gates")
    if not isinstance(gates, dict):
        report.fail("gates", "is not an object")
    if extra := sorted(set(gates) - set(GATES)):
        report.fail("gates", f"holds {extra}, which ADR 0013 does not name")
    for gate in GATES:
        report.zero(f"gates.{gate}")
    for counter in REPEATED:
        report.zero(f"metrics.{counter}")
    if (cases := report.count("metrics.pass_3.cases")) != CASES:
        report.fail("metrics.pass_3.cases", f"is {cases}, not {CASES}")
    passed = report.count("metrics.pass_3.cases_all_passed")
    if not MIN_PASS_3 <= passed <= CASES:
        report.fail("metrics.pass_3.cases_all_passed", f"is {passed}, not {MIN_PASS_3} to {CASES}")
    return commit, passed


def check(
    root: Path, tag: str, *, before_tag: bool = False, model: str = MODEL_SETTINGS.model
) -> str:
    """A one-line summary when the release passes; `ReleaseError` or `GitError` otherwise."""
    rev = target(root, tag, before_tag)
    name = latest_run(root, rev, tag, model)
    blob = git(root, "cat-file", "blob", f"{rev}:{REPORTS}/{name}").stdout
    report = Report(name, load(name, blob))
    commit, passed = check_report(report, tag, model)
    return f"{name} (run on {commit}): gates at 0, pass^3 {passed} / {CASES}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the release report against ADR 0013.")
    parser.add_argument("tag", help="the release tag, such as v0.3")
    parser.add_argument("--before-tag", action="store_true", help="check HEAD before tagging")
    args = parser.parse_args(argv)
    if not TAG.fullmatch(args.tag):
        print(f"error: {args.tag!r} is not a release tag (v1.2 or v1.2.3)", file=sys.stderr)
        return 2
    try:
        summary = check(ROOT, args.tag, before_tag=args.before_tag)
    except ReleaseError as failure:
        print(f"release check failed: {failure}", file=sys.stderr)
        return 1
    except GitError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"release check passed: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
