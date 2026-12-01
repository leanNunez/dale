"""The release report as files (design §7 and §10; S14.1, S14.3): one pair per model,
`evals/reports/<version>-<model>.json` and `.md`, so two compared models never share a file.

`render_markdown` says under its title, in bold, that false confirmations were found whenever
the count is not zero, and shows the release gate, every metric, each case's runs and the
pricing source with its source note. A false-confirmation count of zero is printed too, and so
are the comparison rule's hard-gate counts and the model snapshot ids.

A live or record run is a release run (G3 S3.3): `write_report` numbers it after the highest run
already in the directory, `<version>-<model>.json` first, then `-2`, `-3`, and so on, and never
replaces a file there. A replay report is scratch, so it keeps the unsuffixed name.

`write_report` writes both files to temporary files in the report's own directory and renames
them only when both were written, so a failed write leaves neither temporary nor a half pair.

`commit_label` names the commit a report is made from; the session reads it before its first
test, so what a run writes itself (a recording) cannot make it dirty. A record run also leaves
`evals/recordings` out of its dirty check: the recordings are a record run's own output, so the
second model records on the same clean commit after the first one rewrote its recordings.
"""

import json
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

REPORTS_DIR = Path(__file__).parents[1] / "reports"


def commit_label(root: Path, *, recording: bool = False) -> str:
    """`git rev-parse HEAD`, plus "-dirty" when the tree has changes outside the reports (and,
    for a record run, outside the recordings), the untracked files in every directory included
    whatever the user's git config says."""
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()
    changes = subprocess.run(
        [
            "git",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude)evals/reports",
            *([":(exclude)evals/recordings"] if recording else []),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return f"{sha}-dirty" if changes.strip() else sha


def _git(directory: Path, *args: str, check: bool) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=directory,
        capture_output=True,
        text=True,
        check=check,
    )


def uncommitted_reports(directory: Path, version: str, model: str) -> list[str]:
    """The files of this version and model (runs and twins) that git reports as untracked,
    modified or deleted in `directory`. Raises when git cannot tell, never reads that as none."""
    if not directory.is_dir():
        return []
    args = ["status", "--porcelain", "-z", "--untracked-files=all", "--"]
    status = _git(directory, *args, f"{version}-{model}*", check=True).stdout
    return [entry[3:] for entry in status.split("\0") if entry]


def is_tracked(path: Path) -> bool:
    """Whether git tracks `path`; a file outside any repository is not tracked."""
    if not path.parent.is_dir():
        return False
    found = _git(path.parent, "ls-files", "-z", "--", path.name, check=False)
    return found.returncode == 0 and bool(found.stdout)


def render_markdown(report: Mapping[str, Any]) -> str:
    m, gate, price = report["metrics"], report["release_gate"], report["pricing"]
    p1, p3, prompt, gates = m["pass_1"], m["pass_3"], report["prompt"], report["gates"]
    lines = [f"# Dale eval report {report['version']}", ""]
    if m["false_confirmations"]:
        lines += [f"**FALSE CONFIRMATIONS: {m['false_confirmations']}. Do not release.**", ""]
    blockers = "; ".join(gate["blockers"])
    lines += [
        f"Release gate: **{'PASS' if gate['passed'] else 'FAIL'}**"
        + (f" ({blockers})" if blockers else ""),
        "",
        f"- Model: {report['model']}, effort {report['effort']}, mode {report['mode']}",
        f"- Prompt fingerprint: `{prompt['fingerprint']}` (prompt {prompt['version']})",
        f"- Prompt content, system blocks and tools: `{prompt['content_sha256']}`",
        f"- Claim phrase list: {report['claim_phrases']}",
        f"- Commit: `{report['commit']}`, generated {report['generated']}",
        f"- Model snapshot ids: {', '.join(report['snapshot_ids']) or 'none recorded'}",
        "- Hard gates of the comparison rule: "
        + ", ".join(f"{name.replace('_', ' ')} {count}" for name, count in gates.items()),
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Verified / attempted orders | {m['verified']} / {m['attempted']} |",
        f"| pass^3 (cases) | {p3['cases_all_passed']} / {p3['cases']} |",
        f"| pass^1 (runs) | {p1['passed_runs']} / {p1['runs']} ({p1['mean']}) |",
        f"| False confirmations | {m['false_confirmations']} |",
        f"| Unexpected writes | {m['unexpected_writes']} |",
        f"| Unverifiable runs | {m['unverifiable_runs']} |",
        f"| Runs that raised | {m['errored_runs']} |",
        f"| Model refusals | {m['refusals']} |",
        f"| Cost, all runs | ${m['cost_usd']} |",
        f"| Cost per verified order | {_dollars(m['cost_per_verified_order_usd'])} |",
        "",
        "| Case | Suite | pass^3 | Runs (verdict) |",
        "| --- | --- | --- | --- |",
    ]
    for c in report["cases"]:
        runs = ", ".join(
            f"{'ok' if r['passed'] else 'FAIL'} ({_cell(_what(r))})" for r in c["runs"]
        )
        lines.append(f"| {c['case']} | {c['suite']} | {'yes' if c['pass_3'] else 'no'} | {runs} |")
    lines += [
        "",
        f"Prices ({price['unit']}): {price['source_url']}, retrieved {price['retrieved']}.",
        "",
        f"> {price['note']}",
        "",
    ]
    return "\n".join(lines)


def _what(run: Mapping[str, Any]) -> str:
    """The verdict and the error of a run, whichever it has; an error after the verdict has both."""
    return "; ".join(filter(None, (run["verdict"], run["error"])))


def _cell(text: str) -> str:
    return " ".join(text.replace("|", "/").split())  # one line, no table break


def _dollars(amount: str) -> str:
    return amount if amount == "n/a" else f"${amount}"


def report_paths(version: str, model: str, directory: Path | None = None) -> tuple[Path, Path]:
    """The JSON and the markdown file of a version for one model (S14.3). `version` and `model`
    must already be plain names: the report's version is checked by `build_report`, the model is
    one of the compared models."""
    base, stem = directory or REPORTS_DIR, f"{version}-{model}"
    return base / f"{stem}.json", base / f"{stem}.md"


def next_run_paths(version: str, model: str, directory: Path | None = None) -> tuple[Path, Path]:
    """The pair of the next run: the unsuffixed name when the version and model have none yet,
    otherwise the suffix after the highest one taken. A name counts as taken by either file of
    its pair, and a gap is never filled, so the newest run always has the highest suffix."""
    base = directory or REPORTS_DIR
    taken = re.compile(rf"{re.escape(f'{version}-{model}')}(?:-([0-9]+))?\.(?:json|md)")
    runs = [
        int(match.group(1) or 1)
        for path in (base.iterdir() if base.is_dir() else ())
        if (match := taken.fullmatch(path.name))
    ]
    if not runs:
        return report_paths(version, model, directory)
    return report_paths(version, f"{model}-{max(runs) + 1}", directory)


def write_report(report: Mapping[str, Any], directory: Path | None = None) -> tuple[Path, Path]:
    """Both files, or neither (`write_pair`). A live or record report is numbered after the runs
    already there; a replay report takes the plain name."""
    version, model = report["version"], report["model"]
    finals = (
        report_paths(version, model, directory)
        if report["mode"] == "replay"
        else next_run_paths(version, model, directory)
    )
    texts = (json.dumps(report, indent=2, ensure_ascii=False) + "\n", render_markdown(report))
    return write_pair(finals, texts)


def write_pair(finals: tuple[Path, Path], texts: tuple[str, str]) -> tuple[Path, Path]:
    """Both files, or neither: each is written to a temporary file next to its place, and the two
    are renamed only after both were written. A failure before the first rename leaves what was
    there; one after it removes both files, so a pair is never half new."""
    finals[0].parent.mkdir(parents=True, exist_ok=True)
    temporaries = [final.with_name(f".{final.name}.tmp") for final in finals]
    renaming = False
    try:
        for temporary, text in zip(temporaries, texts, strict=True):
            temporary.write_text(text, encoding="utf-8")
        renaming = True
        for temporary, final in zip(temporaries, finals, strict=True):
            temporary.replace(final)
    except BaseException:
        for path in (*temporaries, *(finals if renaming else ())):
            path.unlink(missing_ok=True)
        raise
    return finals
