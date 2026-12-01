"""Release check (release-gate G3, G4; design §9; ADR 0013): the committed live report of the
default model meets the pre-registered criterion.

    uv run python scripts/check_release.py v0.3 [--before-tag]

It checks the checked-out commit, which must be the one tag `v0.3` names (with `--before-tag`, a
local run before tagging: the tag must not exist yet). The model and the runtime prices are
imported from the working tree, so every guarded path (this script included) must be clean there,
untracked files included, with no assume-unchanged or skip-worktree index flag (either hides an
edit from `git status`), and the imported `dale` must be this checkout's `src/dale`, not another
clone's editable install.

The report is read from that commit's tree, never from the working tree: among
`evals/reports/<tag>-<model>.json`, `-2.json`, `-3.json`, ... the run with the highest suffix
counts, and the runs must be 1 to n with none missing (every run is committed, log D21). Every
field the criterion reads is checked, and nothing defaults to pass: a missing, null or
wrong-typed field fails. The report passes only with `version` equal to the tag, `mode` `live` or
`record` (never `replay`), `commit` a clean 40-hex commit, `model` equal to `MODEL_SETTINGS.model`,
non-empty `snapshot_ids`, the four `gates` (and no other) at 0, the counters the metrics repeat
(`false_confirmations`, `unexpected_writes`, `unverifiable_runs`) at 0, `metrics.pass_3.cases`
equal to 40 and `metrics.pass_3.cases_all_passed` from 35 to 40.

Then the history and the tree (G3 S3.1, S3.2; G4 S4.6; G5): the report's commit is an ancestor
of the checked commit; every commit that adds ADR 0013 is a strict ancestor of every commit that
adds a report of the tag; no path of `GUARDED` differs between the report's commit and the checked
commit; no guarded path is a symlink or a submodule; `evals/cases` holds exactly 40 `*.yaml`
regular files (mode 100644: `ls-tree` lists a symlink as a blob too); and the runtime prices of the
model equal its table in the committed `evals/pricing.toml`.

Reports are frozen (G3 S3.3): no run report of the tag may have been modified, renamed or
deleted after it was added, in any commit of the history, merges included; a rerun is a new `-2`.
A run that was never committed cannot be seen, so every paid run is committed as written.

Git runs with a fixed argv and no shell, in the repository root taken from this file, with every
inherited `GIT_*` variable removed (a hook or `git rebase -x` exports `GIT_DIR` and others), no
system or global configuration (a global `core.excludesFile` could hide an untracked file) and no
fsmonitor (its hook could hide an edit); the tag is checked against `TAG` before any git call, a
commit read from a report against `COMMIT`, and `--` comes before every path.

Exit codes: 0 the release passes; 1 a check failed (the release must not ship); 2 the check could
not run (a tag that is not a version name, a git error or no git).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

import dale
from dale.apps.demo.prices import PRICES, ModelPrices
from dale.brain.application.model_port import MODEL_SETTINGS

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = Path(dale.__file__)  # where the model and the prices were imported from
TAG = re.compile(r"v[0-9]+(?:\.[0-9]+){1,2}")
COMMIT = re.compile(r"[0-9a-f]{40}")
REPORTS = "evals/reports"
MODES = ("live", "record")
GATES = ("false_confirmations", "disallowed_writes", "unverifiable_runs", "gauchada_exceptions")
REPEATED = ("false_confirmations", "unexpected_writes", "unverifiable_runs")
CASES = 40  # ADR 0013: the criterion holds only for a set of exactly 40 cases
MIN_PASS_3 = 35  # ADR 0013: at least 35 of the 40 cases pass all three runs
ADR = "docs/decisions/0013-release-eval-criterion.md"
PRICING = "evals/pricing.toml"
TIERS = ("standard", "long_context")
TIER_PRICES = ("input", "output", "cache_write_5m", "cache_read")
# Design §9: what can change a model request, a tool, a business rule or the grading. This file
# is one of them. Exact paths, read literally: a renamed or deleted record counts as a change.
GUARDED = (
    "src/dale",
    "evals/cases",
    "evals/harness",
    "evals/conftest.py",
    PRICING,
    "migrations",
    "db/roles.sql",
    "uv.lock",
    "pyproject.toml",
    ADR,
    "scripts/check_release.py",
)


class ReleaseError(Exception):
    """A check failed: the release must not ship."""


class GitError(Exception):
    """Git could not answer, so nothing was checked."""


def git(root: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            env=env,
            check=False,
        )
    except OSError as error:  # no git on PATH, or no such root: nothing was checked
        raise GitError(f"git {args[0]} could not run: {error}") from error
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
    status = ["status", "--porcelain", "--untracked-files=all", "--", *GUARDED]
    if changed := [line[3:] for line in git(root, *status).stdout.splitlines()]:
        raise ReleaseError(f"the working tree differs from HEAD in {', '.join(changed)}")
    # `git status` skips a file marked assume-unchanged (a lowercase tag) or skip-worktree (`S`)
    flagged = git(root, "ls-files", "-v", "--", *GUARDED).stdout.splitlines()
    if hidden := [line[2:] for line in flagged if line[0].islower() or line[0] == "S"]:
        raise ReleaseError(f"an index flag hides edits to: {', '.join(hidden)}")
    return head


def check_package(root: Path, package: Path) -> None:
    """The model and the prices come from the imported `dale`, which must be `root`'s."""
    source = (root / "src/dale").resolve()
    if not package.resolve().is_relative_to(source):
        raise ReleaseError(f"dale is imported from {package.parent}, not from {source}")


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


def check_runs_kept(root: Path, rev: str, tag: str) -> None:
    """G3 S3.3: a run report of the tag (`<tag>-<model>.json`, `-2.json`, ..., and the `.md` twins,
    any model) is never modified, renamed (a deletion, `--no-renames`) or deleted after it was
    added. The log has the whole history and diffs each merge against each parent (`--full-history
    -m`), so a dropped branch or an edit made only in a merge shows. `<tag>-comparison.*` is
    regenerated by the comparison tool and is not a run. A run never committed cannot be seen."""
    log = ["log", "--full-history", "-m", "--diff-filter=MD", "--no-renames", "-z"]
    log += ["--name-only", "--format=", rev, "--", REPORTS]
    run = re.compile(rf"{re.escape(REPORTS)}/{re.escape(tag)}-([^/]+?)(?:-[0-9]+)?\.(?:json|md)")
    names = sorted(set(filter(None, git(root, *log).stdout.split("\0"))))
    if kept := [n for n in names if (m := run.fullmatch(n)) and m.group(1) != "comparison"]:
        raise ReleaseError(
            f"{', '.join(kept)} was modified or deleted after it was added (G3 S3.3): "
            "a rerun adds a new run and leaves the earlier ones as they were"
        )


def is_ancestor(root: Path, older: str, newer: str) -> bool:
    return git(root, "merge-base", "--is-ancestor", older, newer, ok=(0, 1)).returncode == 0


def adding_commits(root: Path, rev: str, path: str, tag: str | None = None) -> list[str]:
    """The commits in `rev`'s history that add `path` (with `tag`, a report of the tag in it), in
    the whole history so a branch a merge dropped counts; merges are not diffed (a merge that
    brings the files in did not write them)."""
    log = ["log", "--full-history", "--diff-filter=A", "--name-only", "--format=commit %H"]
    log += [rev, "--", path]
    found: list[str] = []
    current = ""
    for line in git(root, *log).stdout.splitlines():
        if line.startswith("commit "):
            current = line.removeprefix("commit ")
        elif line and (tag is None or line.startswith(f"{REPORTS}/{tag}-")):
            found += [current] if current not in found else []
    return found


def check_history(root: Path, commit: str, rev: str, tag: str) -> None:
    exists = git(root, "cat-file", "-e", f"{commit}^{{commit}}", ok=(0, 1, 128))
    if exists.returncode != 0:
        raise ReleaseError(f"the report's commit {commit} is not a commit of this repository")
    if not is_ancestor(root, commit, rev):
        raise ReleaseError(f"the report's commit {commit} is not an ancestor of {rev} (G5 S5.3)")
    criteria, reports = adding_commits(root, rev, ADR), adding_commits(root, rev, REPORTS, tag)
    if not criteria or not reports:
        raise ReleaseError(f"no commit adds {ADR}, or none adds a {tag} report, in {rev}")
    for criterion in criteria:
        for report in reports:
            if criterion == report or not is_ancestor(root, criterion, report):
                raise ReleaseError(
                    f"ADR 0013's commit {criterion} does not precede the report commit {report}"
                )


def modes(root: Path, *ls_tree: str) -> list[tuple[str, str]]:
    """`(mode, path)` of each `git ls-tree` entry: a symlink is mode 120000 (and a `blob` too), a
    submodule 160000."""
    listing = git(root, "ls-tree", "-z", *ls_tree).stdout.split("\0")
    return [(entry.split(" ", 1)[0], entry.split("\t", 1)[1]) for entry in filter(None, listing)]


def check_tree(root: Path, commit: str, rev: str) -> None:
    diff = ["diff", "-z", "--name-only", "--no-renames", commit, rev, "--", *GUARDED]
    if changed := [path for path in git(root, *diff).stdout.split("\0") if path]:
        raise ReleaseError(f"changed after the report commit: {', '.join(changed)}")
    guarded = modes(root, "-r", rev, "--", *GUARDED)
    if links := [path for mode, path in guarded if mode not in ("100644", "100755")]:
        raise ReleaseError(f"not a regular file at {rev}: {', '.join(links)}")
    files = 0
    for mode, path in modes(root, rev, "--", "evals/cases/"):
        if mode != "100644" or not path.endswith(".yaml"):
            raise ReleaseError(f"{path.removeprefix('evals/cases/')} is not a case file")
        files += 1
    if files != CASES:
        raise ReleaseError(f"evals/cases holds {files} case files, not {CASES} (G3 S3.2)")


def _price(value: object, where: str) -> Decimal:
    if type(value) not in (int, float):
        raise ReleaseError(f"{PRICING}: {where} is not a number")
    return Decimal(str(value))


def eval_prices(text: str, model: str) -> dict[str, object]:
    """The model's table in the pricing file, flattened like `runtime_prices`."""
    try:
        table = tomllib.loads(text)["models"][model]
        flat: dict[str, object] = {
            "threshold": table["long_context_threshold_tokens"],
            "retrieved": date.fromisoformat(table["source"]["retrieved"]),
        }
        for tier in TIERS:
            for name in TIER_PRICES:
                flat[f"{tier}.{name}"] = _price(table[tier][name], f"{tier}.{name}")
    except (tomllib.TOMLDecodeError, KeyError, TypeError, ValueError) as error:
        raise ReleaseError(f"{PRICING} has no readable table for {model} ({error!r})") from None
    if type(flat["threshold"]) is not int:
        raise ReleaseError(f"{PRICING}: the threshold of {model} is not an integer")
    return flat


def runtime_prices(entry: ModelPrices) -> dict[str, object]:
    flat: dict[str, object] = {"threshold": entry.threshold, "retrieved": entry.retrieved}
    for tier in TIERS:
        for name in TIER_PRICES:
            flat[f"{tier}.{name}"] = getattr(getattr(entry, tier), name)
    return flat


def check_prices(root: Path, rev: str, model: str, prices: Mapping[str, ModelPrices]) -> None:
    if model not in prices:
        raise ReleaseError(f"no runtime prices for {model} in dale.apps.demo.prices")
    found = git(root, "cat-file", "blob", f"{rev}:{PRICING}", ok=(0, 128))
    if found.returncode != 0:
        raise ReleaseError(f"no {PRICING} at {rev}")
    want, have = eval_prices(found.stdout, model), runtime_prices(prices[model])
    if differ := [key for key in want if want[key] != have[key]]:
        raise ReleaseError(f"the runtime prices of {model} differ from {PRICING}: {differ}")


def check(
    root: Path,
    tag: str,
    *,
    before_tag: bool = False,
    model: str = MODEL_SETTINGS.model,
    prices: Mapping[str, ModelPrices] = PRICES,
) -> str:
    """A one-line summary when the release passes; `ReleaseError` or `GitError` otherwise."""
    rev = target(root, tag, before_tag)
    check_runs_kept(root, rev, tag)
    name = latest_run(root, rev, tag, model)
    blob = git(root, "cat-file", "blob", f"{rev}:{REPORTS}/{name}").stdout
    report = Report(name, load(name, blob))
    commit, passed = check_report(report, tag, model)
    check_history(root, commit, rev, tag)
    check_tree(root, commit, rev)
    check_prices(root, rev, model, prices)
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
        check_package(ROOT, PACKAGE)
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
