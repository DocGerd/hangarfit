"""Tests for scripts/check_dependabot_runs.py (Dependabot run-health monitor)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_dependabot_runs.py"
_spec = importlib.util.spec_from_file_location("check_dependabot_runs", _SCRIPT)
assert _spec is not None and _spec.loader is not None
cdr = importlib.util.module_from_spec(_spec)
sys.modules["check_dependabot_runs"] = cdr
_spec.loader.exec_module(cdr)

DEP_PATH = "dynamic/dependabot/dependabot-updates"
GRAPH_PATH = "dynamic/dependabot/update-graph"


def _stamped(text: str) -> str:
    """Prefix each line with a GitHub-Actions-style timestamp (and a BOM on line 1)."""
    lines = [f"2026-12-18T10:41:31.{i:07d}Z {ln}" for i, ln in enumerate(text.splitlines())]
    return "\ufeff" + "\n".join(lines) + "\n"


# Trimmed from real Dependabot job logs.
CRASH_LOG = _stamped("""2026/12/14 11:06:58 ERROR <job_1> call_validation.rb:331
Dependabot encountered '3' error(s) during execution, please check the logs for more details.
+----------------------------------------------+
|        Dependencies failed to update         |
+--------------+---------------+---------------+
| Dependency   | Error Type    | Error Details |
+--------------+---------------+---------------+
| pytest       | unknown_error | null          |
| pytest-xdist | unknown_error | null          |
| ruff         | unknown_error | null          |
+--------------+---------------+---------------+
Failure running container 2fc0: Error: Command failed with exit code 1
""")

SINGLE_CRASH_LOG = _stamped("""+--------------------------------------------+
|       Dependencies failed to update        |
+------------+---------------+---------------+
| Dependency | Error Type    | Error Details |
+------------+---------------+---------------+
| pillow     | unknown_error | null          |
+------------+---------------+---------------+
""")

SECURITY_LOG = _stamped("""
+-------------------------------------------------------------------------+
|                                 Errors                                  |
+------------------------------+------------------------------------------+
| Type                         | Details                                  |
+------------------------------+------------------------------------------+
| security_update_not_possible | {                                        |
|                              |   "dependency-name": "minimatch",        |
|                              |   "latest-resolvable-version": "10.2.6", |
|                              |   "lowest-non-vulnerable-version": null, |
|                              |   "conflicting-dependencies": []         |
|                              | }                                        |
+------------------------------+------------------------------------------+
""")

OTHER_TWO_COL_LOG = SECURITY_LOG.replace(
    "security_update_not_possible", "dependency_file_not_found "
)

MIXED_LOG = SECURITY_LOG + SINGLE_CRASH_LOG


def _run(
    run_id: int = 1,
    path: str = DEP_PATH,
    status: str = "completed",
    conclusion: str | None = "failure",
    name: str = "pip in /.",
):
    return {
        "id": run_id,
        "path": path,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
        "created_at": "2026-12-18T10:38:19Z",
    }


# ---------------------------------------------------------------- parsing


def test_parse_three_column_table_with_bom_and_timestamps():
    errors = cdr.parse_errors(CRASH_LOG)
    assert [(e.dependency, e.type) for e in errors] == [
        ("pytest", "unknown_error"),
        ("pytest-xdist", "unknown_error"),
        ("ruff", "unknown_error"),
    ]


def test_parse_two_column_multiline_detail_extracts_dependency():
    errors = cdr.parse_errors(SECURITY_LOG)
    assert len(errors) == 1
    assert errors[0].type == "security_update_not_possible"
    assert errors[0].dependency == "minimatch"


def test_parse_ignores_text_without_table():
    assert cdr.parse_errors("2026-12-18T10:41:31.0Z nothing to see here\n") == []
    assert cdr.parse_errors("") == []


def test_parse_header_without_rows_yields_nothing():
    log = "\n".join(SINGLE_CRASH_LOG.splitlines()[:5])
    assert cdr.parse_errors(log) == []


# ---------------------------------------------------------- classification


def test_updater_crash_is_failure():
    v = cdr.classify_log(CRASH_LOG)
    assert v.severity == "failure"
    assert v.dependencies == ["pytest", "pytest-xdist", "ruff"]


def test_security_update_not_possible_alone_is_warning():
    v = cdr.classify_log(SECURITY_LOG)
    assert v.severity == "warning"
    assert v.dependencies == ["minimatch"]


def test_mixed_errors_are_failure_naming_only_the_non_security_deps():
    v = cdr.classify_log(MIXED_LOG)
    assert v.severity == "failure"
    assert v.dependencies == ["pillow"]


def test_other_error_type_is_failure():
    assert cdr.classify_log(OTHER_TWO_COL_LOG).severity == "failure"


@pytest.mark.parametrize("log", ["", "garbled \x00\x01 | | |\n+--+\n", "just some text\n"])
def test_empty_or_unrecognised_log_fails_closed(log):
    v = cdr.classify_log(log)
    assert v.severity == "failure"
    assert v.reason


# ------------------------------------------------------------ run handling


def test_filter_runs_keeps_only_dependabot_updates_path():
    runs = [_run(1), _run(2, path=GRAPH_PATH), _run(3, path=".github/workflows/ci.yml")]
    assert [r["id"] for r in cdr.filter_runs(runs)] == [1]


def test_check_runs_skips_ok_conclusions_and_unfinished_runs():
    runs = [
        _run(1, conclusion="success"),
        _run(2, conclusion="skipped"),
        _run(3, conclusion="neutral"),
        _run(4, conclusion="cancelled"),
        _run(5, status="in_progress", conclusion=None),
        _run(6, conclusion="failure"),
    ]
    fetched = []

    def fetch(run):
        fetched.append(run["id"])
        return SECURITY_LOG

    findings = cdr.check_runs(runs, fetch)
    assert fetched == [6]
    assert [f.run["id"] for f in findings] == [6]
    assert findings[0].severity == "warning"


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure", None])
def test_check_runs_examines_other_conclusions(conclusion):
    findings = cdr.check_runs([_run(7, conclusion=conclusion)], lambda r: CRASH_LOG)
    assert [f.severity for f in findings] == ["failure"]


def test_undownloadable_log_is_failure_and_flagged_as_api_error():
    def fetch(run):
        raise cdr.GhError("HTTP 410")

    findings = cdr.check_runs([_run(8)], fetch)
    assert findings[0].severity == "failure"
    assert findings[0].api_error is True
    assert "HTTP 410" in findings[0].reason


# -------------------------------------------------------------- rendering


def test_annotation_escapes_newlines_and_percent():
    assert cdr.annotation("error", "a%b\nc\rd") == "::error::a%25b%0Ac%0Dd"


def test_failure_annotation_names_run_dependencies_and_url():
    f = cdr.check_runs([_run(9, name="pip in /. - Update #1")], lambda r: CRASH_LOG)[0]
    line = cdr.render_annotation(f, report_only=False)
    assert line.startswith("::error::")
    assert "pip in /. - Update #1" in line
    assert "pytest" in line
    assert "https://github.com/o/r/actions/runs/9" in line
    assert "\n" not in line


def test_report_only_downgrades_failures_to_warnings():
    f = cdr.check_runs([_run(9)], lambda r: CRASH_LOG)[0]
    assert cdr.render_annotation(f, report_only=True).startswith("::warning::")


def test_summary_table_lists_findings_and_escapes_pipes():
    f = cdr.check_runs([_run(9, name="a | b")], lambda r: CRASH_LOG)[0]
    md = cdr.render_summary([f], total=3)
    assert "| Severity |" in md
    assert "a \\| b" in md
    assert "pytest" in md


def test_since_is_window_days_before_now():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    assert cdr.since_timestamp(8, now) == "2026-12-10T12:00:00Z"


# ------------------------------------------------------------------- main


class FakeGh:
    """Stands in for the `gh api` layer; records every call's args."""

    def __init__(self, runs, logs=None, list_error=None, log_error=None):
        self.runs = runs
        self.logs = logs or {}
        self.list_error = list_error
        self.log_error = log_error
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        endpoint = next(a for a in args if a.startswith("repos/"))
        if "/actions/runs?" in endpoint:
            if self.list_error:
                raise cdr.GhError(self.list_error)
            return "".join(json.dumps(r) + "\n" for r in self.runs)
        if endpoint.endswith("/jobs"):
            run_id = int(endpoint.split("/actions/runs/")[1].split("/")[0])
            return f"{run_id}00\n"
        if self.log_error:
            raise cdr.GhError(self.log_error)
        job_id = int(endpoint.split("/actions/jobs/")[1].split("/")[0])
        return self.logs[job_id // 100]


NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


def _main(argv, gh, env=None):
    env = {"GITHUB_REPOSITORY": "o/r"} if env is None else env
    return cdr.main(argv, gh=gh, now=NOW, env=env)


def test_main_failure_exits_1_and_warning_exits_0(capsys):
    gh = FakeGh([_run(1), _run(2)], {1: CRASH_LOG, 2: SECURITY_LOG})
    assert _main([], gh) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "::warning::" in out

    gh = FakeGh([_run(2)], {2: SECURITY_LOG})
    assert _main([], gh) == 0


def test_main_queries_dynamic_events_in_window_paginated_for_given_repo():
    gh = FakeGh([_run(1, conclusion="success")])
    assert _main(["--repo", "x/y", "--days", "3"], gh, env={}) == 0
    first = gh.calls[0]
    assert "--paginate" in first
    endpoint = next(a for a in first if a.startswith("repos/"))
    assert endpoint.startswith("repos/x/y/actions/runs?")
    assert "event=dynamic" in endpoint
    assert "2026-12-15T12%3A00%3A00Z" in endpoint


def test_main_zero_dependabot_runs_fails_closed_even_report_only():
    gh = FakeGh([_run(1, path=GRAPH_PATH)])
    assert _main([], gh) == 1
    assert _main(["--report-only"], gh) == 1


def test_main_list_api_error_fails_closed_even_report_only(capsys):
    gh = FakeGh([], list_error="HTTP 403")
    assert _main([], gh) == 1
    assert _main(["--report-only"], gh) == 1
    assert "::error::" in capsys.readouterr().out


def test_main_log_api_error_still_fails_in_report_only():
    gh = FakeGh([_run(1)], log_error="HTTP 500")
    assert _main([], gh) == 1
    assert _main(["--report-only"], gh) == 1


def test_main_report_only_exits_0_for_run_failures_and_emits_warnings(capsys):
    gh = FakeGh([_run(1)], {1: CRASH_LOG})
    assert _main(["--report-only"], gh) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "::error::" not in out


def test_main_missing_repo_is_an_error():
    assert _main([], FakeGh([]), env={}) == 1


def test_main_writes_step_summary(tmp_path):
    summary = tmp_path / "summary.md"
    gh = FakeGh([_run(1)], {1: CRASH_LOG})
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_STEP_SUMMARY": str(summary)}
    assert _main([], gh, env=env) == 1
    assert "pytest" in summary.read_text()
