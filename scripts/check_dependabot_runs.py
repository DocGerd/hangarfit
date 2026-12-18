#!/usr/bin/env python3
"""Surface failed Dependabot update runs.

A failed Dependabot run opens no PR and sends no notification, so it looks like
"nothing to update". This lists recent Dependabot update runs, classifies each
unsuccessful run and reports them as annotations plus a step summary.

Runs whose only errors say there was nothing to do are warnings. Everything
else fails, including cancelled runs, logs that cannot be parsed or downloaded,
and a weekly update with no completed run.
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
NOTHING_TO_DO_ERROR_TYPES = frozenset(
    {
        "pull_request_exists_for_latest_version",
        "pull_request_exists_for_security_update",
        "security_update_not_needed",
    }
)
OK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
# GitHub reports a job that hit its time limit as "cancelled".
UNFINISHED_CONCLUSIONS = frozenset({"cancelled", "timed_out"})
ALLOW_ESCAPES_FLAG = "--allow-escape-sequences"
# Run names of the weekly entries in .github/dependabot.yml, as the API reports
# them. Security, refresh and group runs read "... for <dep> - Update #..." instead,
# but a run caused by a dependabot.yml change has the same name as a weekly one.
WEEKLY_RUN_PREFIXES = ("pip in /. - Update #", "npm_and_yarn in /viewer - Update #")
# Dependabot's Monday runs can slip to Tuesday.
WEEKLY_RUN_GRACE = timedelta(hours=48)
# Just over a week: consecutive weekly checks overlap even if one is delayed,
# without reporting the previous Monday's runs again.
DEFAULT_WINDOW_DAYS = 7.5
MAX_LISTED_DEPENDENCIES = 10

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ?")
_DEPENDENCY_NAME = re.compile(r'"dependency-name"\s*:\s*"([^"]+)"')
_ANNOUNCED_ERRORS = re.compile(r"Dependabot encountered '(\d+)' error")
_ESCAPE_SEQUENCE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\n]*(?:\x07|\x1b\\|\x9c)?"  # OSC
    r"|\x1b[ -/]*[0-~]"  # everything else
)
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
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


def clean(text: str) -> str:
    """Make log or API text safe to parse and print; newlines are kept."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL.sub("", _ESCAPE_SEQUENCE.sub("", text))
    # The Actions runner obeys "##[command]" anywhere in a line.
    return text.replace("##[", "## [")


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

    for raw in clean(log).splitlines():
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
    real = [e for e in errors if e.type not in NOTHING_TO_DO_ERROR_TYPES]
    shown = real or errors
    dependencies = _unique([e.dependency for e in shown])
    types = ", ".join(_unique([e.type for e in shown]))
    if real:
        return Verdict("failure", dependencies, f"error types: {types}")
    if sum(map(int, _ANNOUNCED_ERRORS.findall(log))) != len(errors):
        return Verdict(
            "failure", dependencies, "the job log's error tables could not be fully read"
        )
    return Verdict(
        "warning",
        dependencies,
        f"a pull request already exists or no security update is needed ({types})",
    )


def filter_runs(runs: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    return [r for r in runs if r.get("path") == UPDATE_PATH]


def _created_at(run: Mapping[str, object]) -> datetime | None:
    try:
        created = datetime.strptime(str(run.get("created_at")), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return created.replace(tzinfo=UTC)


def checked_monday(now: datetime) -> datetime:
    """Start (UTC) of the latest Monday whose weekly runs have had time to complete."""
    day = (now - WEEKLY_RUN_GRACE).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


def missing_weekly_runs(runs: Sequence[Mapping[str, object]], now: datetime) -> list[str]:
    monday = checked_monday(now)
    names = [
        str(r.get("name"))
        for r in runs
        if r.get("status") == "completed" and (created := _created_at(r)) and created >= monday
    ]
    return [p for p in WEEKLY_RUN_PREFIXES if not any(n.startswith(p) for n in names)]


def check_runs(
    runs: Sequence[Mapping[str, object]], fetch_log: Callable[[Mapping[str, object]], str]
) -> list[Finding]:
    findings: list[Finding] = []
    for run in runs:
        if run.get("status") != "completed" or run.get("conclusion") in OK_CONCLUSIONS:
            continue
        if run.get("conclusion") in UNFINISHED_CONCLUSIONS:
            findings.append(Finding(run, "failure", reason="run was cancelled or timed out"))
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


def timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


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
    kind = "failed" if finding.severity == "failure" else "had nothing to do"
    parts = [f"Dependabot run '{_run_label(finding.run)}' {kind}"]
    if finding.dependencies:
        parts.append(f"dependencies: {_deps_text(finding.dependencies)}")
    parts.append(finding.reason)
    parts.append(str(finding.run.get("html_url", "")))
    return annotation("error" if is_error else "warning", "; ".join(p for p in parts if p))


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_summary(findings: Sequence[Finding], total: int, missing: Sequence[str] = ()) -> str:
    failures = sum(f.severity == "failure" for f in findings)
    warnings = len(findings) - failures
    lines = [
        "## Dependabot run health",
        "",
        f"{total} update runs checked: {failures} failed, {warnings} warning.",
    ]
    for prefix in missing:
        lines += ["", f"No weekly run completed: `{prefix}`"]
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
        raise GhError(f"gh exited {proc.returncode}: {clean(proc.stderr).strip()[:500]}")
    return proc.stdout


def list_runs(repo: str, since: str, gh: Callable[[Sequence[str]], str]) -> list[dict]:
    query = urlencode({"event": "dynamic", "created": f">={since}", "per_page": 100})
    out = gh(
        ["api", "--paginate", f"repos/{repo}/actions/runs?{query}", "--jq", ".workflow_runs[]"]
    )
    try:
        runs = [json.loads(line) for line in out.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise GhError(f"unparseable run list: {exc}") from exc
    return [{k: clean(v) if isinstance(v, str) else v for k, v in run.items()} for run in runs]


def _download_log(repo: str, job_id: str, gh: Callable[[Sequence[str]], str]) -> str:
    args = ["api", f"repos/{repo}/actions/jobs/{job_id}/logs"]
    try:
        return gh(args)
    except GhError as exc:
        # Newer gh versions refuse coloured logs without this flag; older ones reject it.
        if ALLOW_ESCAPES_FLAG not in str(exc):
            raise
    return gh([*args, ALLOW_ESCAPES_FLAG])


def fetch_run_log(repo: str, run_id: object, gh: Callable[[Sequence[str]], str]) -> str:
    out = gh(["api", f"repos/{repo}/actions/runs/{run_id}/jobs", "--jq", ".jobs[].id"])
    job_ids = out.split()
    if not job_ids:
        raise GhError("run has no jobs")
    return "\n".join(_download_log(repo, job_id, gh) for job_id in job_ids)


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
    parser.add_argument(
        "--days",
        type=float,
        default=DEFAULT_WINDOW_DAYS,
        help="look-back window for failed runs, in days (default: %(default)s)",
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="report failed runs as warnings and exit 0; "
        "API errors and missing weekly runs still fail",
    )
    args = parser.parse_args(argv)

    def fail(message: str) -> int:
        print(annotation("error", message))
        return 1

    if not args.repo:
        return fail("no repository: pass --repo or set GITHUB_REPOSITORY")
    if not args.days > 0:  # also rejects nan
        return fail("--days must be greater than 0")

    now = now or datetime.now(UTC)
    since = now - timedelta(days=args.days)
    monday = checked_monday(now)
    try:
        runs = filter_runs(list_runs(args.repo, timestamp(min(since, monday)), gh))
    except GhError as exc:
        return fail(f"could not list Dependabot runs: {exc}")
    missing = missing_weekly_runs(runs, now)
    for prefix in missing:
        fail(
            f"no weekly run named '{prefix}...' completed since {timestamp(monday)}; possible "
            "causes to check: Dependabot is paused or disabled, or the entry's "
            "open-pull-requests-limit is reached"
        )

    # A run without a usable creation time is inspected rather than dropped.
    recent = [r for r in runs if (created := _created_at(r)) is None or created >= since]
    findings = check_runs(recent, lambda run: fetch_run_log(args.repo, run["id"], gh))
    for finding in findings:
        print(render_annotation(finding, args.report_only))
    summary_text = render_summary(findings, len(recent), missing)
    print(summary_text)
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary_text)

    if missing or any(f.api_error for f in findings):
        return 1
    if not args.report_only and any(f.severity == "failure" for f in findings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
