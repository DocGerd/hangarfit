#!/usr/bin/env python3
"""Surface failed Dependabot update runs.

A failed Dependabot run opens no PR and sends no notification, so it looks like
"nothing to update". This lists recent Dependabot update runs, classifies each
failed run from its job log and reports them as annotations plus a step summary.

Runs whose only errors are `security_update_not_possible` are warnings: the
advisory has no fixed version resolvable upstream, which the repo cannot fix.
Everything else, including logs that cannot be parsed or downloaded, fails.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

# event=dynamic also carries dependency-graph runs and other Dependabot jobs.
UPDATE_PATH = "dynamic/dependabot/dependabot-updates"
BENIGN_ERROR_TYPE = "security_update_not_possible"
OK_CONCLUSIONS = frozenset({"success", "skipped", "neutral", "cancelled"})
MAX_LISTED_DEPENDENCIES = 10

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")
_DEPENDENCY_NAME = re.compile(r'"dependency-name"\s*:\s*"([^"]+)"')
# Header row (lower-cased cells) -> number of columns of that table layout.
_HEADERS = {
    ("dependency", "error type", "error details"): 3,
    ("type", "details"): 2,
}


class GhError(RuntimeError):
    """A `gh api` call failed."""


@dataclass(frozen=True)
class DependabotError:
    dependency: str
    type: str


@dataclass(frozen=True)
class Verdict:
    severity: str  # "failure" | "warning"
    dependencies: list[str]
    reason: str


@dataclass(frozen=True)
class Finding:
    run: Mapping[str, object]
    severity: str
    dependencies: list[str] = field(default_factory=list)
    reason: str = ""
    api_error: bool = False


# ------------------------------------------------------------ pure logic


def _cells(line: str, ncols: int) -> list[str]:
    inner = line.strip().removeprefix("|").removesuffix("|")
    return [c.strip() for c in inner.split("|", ncols - 1)]


def parse_errors(log: str) -> list[DependabotError]:
    """Extract rows of Dependabot's end-of-run error tables."""
    errors: list[DependabotError] = []
    ncols = 0
    current: list[str] | None = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        if ncols == 3:
            dep, etype = current[0], current[1]
        else:
            match = _DEPENDENCY_NAME.search(current[1])
            dep, etype = (match.group(1) if match else "(unknown)"), current[0]
        if etype:
            errors.append(DependabotError(dep or "(unknown)", etype))
        current = None

    for raw in log.splitlines():
        line = _TIMESTAMP.sub("", raw.lstrip("\ufeff")).strip()
        if line.startswith("+"):
            flush()
            continue
        if not line.startswith("|"):
            flush()
            ncols = 0
            continue
        header = tuple(c.lower() for c in line.strip("|").split("|"))
        header = tuple(c.strip() for c in header)
        if header in _HEADERS:
            flush()
            ncols = _HEADERS[header]
            continue
        if not ncols:
            continue
        cells = _cells(line, ncols)
        if len(cells) != ncols:
            continue
        if ncols == 3 and not cells[0] and not cells[1]:
            continue  # continuation of a multi-line detail
        if ncols == 2 and not cells[0]:
            if current is not None:
                current[1] += "\n" + cells[1]
            continue
        flush()
        current = cells
    flush()
    return errors


def _unique(items: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(items))


def classify_log(log: str) -> Verdict:
    errors = parse_errors(log)
    if not errors:
        return Verdict("failure", [], "no Dependabot error table found in the job log")
    real = [e for e in errors if e.type != BENIGN_ERROR_TYPE]
    if not real:
        return Verdict(
            "warning",
            _unique([e.dependency for e in errors]),
            f"{BENIGN_ERROR_TYPE}: no fixed version resolvable upstream",
        )
    return Verdict(
        "failure",
        _unique([e.dependency for e in real]),
        "error types: " + ", ".join(_unique([e.type for e in real])),
    )


def filter_runs(runs: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    return [r for r in runs if r.get("path") == UPDATE_PATH]


def check_runs(
    runs: Sequence[Mapping[str, object]], fetch_log: Callable[[Mapping[str, object]], str]
) -> list[Finding]:
    findings: list[Finding] = []
    for run in runs:
        if run.get("status") != "completed" or run.get("conclusion") in OK_CONCLUSIONS:
            continue
        try:
            log = fetch_log(run)
        except GhError as exc:
            findings.append(
                Finding(run, "failure", reason=f"job log unavailable: {exc}", api_error=True)
            )
            continue
        verdict = classify_log(log)
        findings.append(Finding(run, verdict.severity, verdict.dependencies, verdict.reason))
    return findings


def since_timestamp(days: int, now: datetime) -> str:
    return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# -------------------------------------------------------------- rendering


def annotation(level: str, message: str) -> str:
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level}::{escaped}"


def _run_label(run: Mapping[str, object]) -> str:
    return str(run.get("name") or run.get("display_title") or run.get("id"))


def _deps_text(deps: Sequence[str]) -> str:
    shown = ", ".join(deps[:MAX_LISTED_DEPENDENCIES])
    extra = len(deps) - MAX_LISTED_DEPENDENCIES
    return shown + (f" (+{extra} more)" if extra > 0 else "")


def render_annotation(finding: Finding, report_only: bool) -> str:
    is_error = finding.severity == "failure" and (not report_only or finding.api_error)
    kind = "failed" if finding.severity == "failure" else "has an unfixable advisory"
    parts = [f"Dependabot run '{_run_label(finding.run)}' {kind}"]
    if finding.dependencies:
        parts.append(f"dependencies: {_deps_text(finding.dependencies)}")
    parts.append(finding.reason)
    parts.append(str(finding.run.get("html_url", "")))
    return annotation("error" if is_error else "warning", "; ".join(p for p in parts if p))


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_summary(findings: Sequence[Finding], total: int) -> str:
    failures = sum(f.severity == "failure" for f in findings)
    warnings = len(findings) - failures
    lines = [
        "## Dependabot run health",
        "",
        f"{total} update runs checked: {failures} failed, {warnings} warning.",
    ]
    if findings:
        lines += ["", "| Severity | Run | Dependencies | Reason |", "| --- | --- | --- | --- |"]
        for f in findings:
            run = f"[{_md(_run_label(f.run))}]({f.run.get('html_url', '')})"
            lines.append(
                f"| {f.severity} | {run} | {_md(_deps_text(f.dependencies))} | {_md(f.reason)} |"
            )
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------- fetch layer


def run_gh(args: Sequence[str]) -> str:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError(f"gh failed to run: {exc}") from exc
    if proc.returncode != 0:
        raise GhError(f"gh exited {proc.returncode}: {proc.stderr.strip()[:500]}")
    return proc.stdout


def list_runs(repo: str, since: str, gh: Callable[[Sequence[str]], str]) -> list[dict]:
    query = urlencode({"event": "dynamic", "created": f">={since}", "per_page": 100})
    out = gh(
        ["api", "--paginate", f"repos/{repo}/actions/runs?{query}", "--jq", ".workflow_runs[]"]
    )
    try:
        return [json.loads(line) for line in out.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise GhError(f"unparseable run list: {exc}") from exc


def fetch_run_log(repo: str, run_id: object, gh: Callable[[Sequence[str]], str]) -> str:
    out = gh(["api", f"repos/{repo}/actions/runs/{run_id}/jobs", "--jq", ".jobs[].id"])
    job_ids = out.split()
    if not job_ids:
        raise GhError("run has no jobs")
    return "\n".join(gh(["api", f"repos/{repo}/actions/jobs/{jid}/logs"]) for jid in job_ids)


# -------------------------------------------------------------------- main


def main(
    argv: Sequence[str] | None = None,
    *,
    gh: Callable[[Sequence[str]], str] = run_gh,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    env = os.environ if env is None else env
    summary = (__doc__ or "").strip().splitlines()
    parser = argparse.ArgumentParser(description=summary[0] if summary else None)
    parser.add_argument("--repo", default=env.get("GITHUB_REPOSITORY"), help="owner/name")
    parser.add_argument("--days", type=int, default=8, help="look-back window in days")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="report failed runs as warnings and exit 0; API errors still fail",
    )
    args = parser.parse_args(argv)

    def fail(message: str) -> int:
        print(annotation("error", message))
        return 1

    if not args.repo:
        return fail("no repository: pass --repo or set GITHUB_REPOSITORY")
    if args.days < 1:
        return fail("--days must be at least 1")

    since = since_timestamp(args.days, now or datetime.now(UTC))
    try:
        runs = filter_runs(list_runs(args.repo, since, gh))
    except GhError as exc:
        return fail(f"could not list Dependabot runs: {exc}")
    if not runs:
        return fail(
            f"no Dependabot update runs since {since}; the weekly schedule guarantees some, "
            "so Dependabot is disabled or this query is broken"
        )

    findings = check_runs(runs, lambda run: fetch_run_log(args.repo, run["id"], gh))
    for finding in findings:
        print(render_annotation(finding, args.report_only))
    summary_text = render_summary(findings, len(runs))
    print(summary_text)
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary_text)

    if any(f.api_error for f in findings):
        return 1
    if not args.report_only and any(f.severity == "failure" for f in findings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
