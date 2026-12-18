"""Tests for scripts/check_dependabot_runs.py (Dependabot run-health monitor)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "check_dependabot_runs.py"
_spec = importlib.util.spec_from_file_location("check_dependabot_runs", _SCRIPT)
assert _spec is not None and _spec.loader is not None
cdr = importlib.util.module_from_spec(_spec)
sys.modules["check_dependabot_runs"] = cdr
_spec.loader.exec_module(cdr)

DEP_PATH = "dynamic/dependabot/dependabot-updates"
GRAPH_PATH = "dynamic/dependabot/update-graph"
ESCAPE_FLAG = "--allow-escape-sequences"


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


def _benign_log(error_type: str, announced: int = 1) -> str:
    """Modelled on dependabot-core's job-error table; not taken from a real run."""
    width = len(error_type)
    border = f"+-{'-' * width}-+------------------------------------+"
    details = [
        "{",
        '  "updated-dependencies": [',
        "    {",
        '      "dependency-name": "esbuild"',
        "    }",
        "  ]",
        "}",
    ]
    rows = [
        f"| {error_type if i == 0 else '':<{width}} | {detail:<34} |"
        for i, detail in enumerate(details)
    ]
    return _stamped(
        "\n".join(
            [
                f"Dependabot encountered '{announced}' error(s) during execution, please check",
                border,
                f"| {'Type':<{width}} | {'Details':<34} |",
                border,
                *rows,
                border,
            ]
        )
    )


BENIGN_TYPES = [
    "pull_request_exists_for_latest_version",
    "pull_request_exists_for_security_update",
    "security_update_not_needed",
]
BENIGN_LOG = _benign_log(BENIGN_TYPES[0])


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


NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
WEDNESDAY_CHECK = datetime(2026, 12, 23, 7, 0, tzinfo=UTC)
WEEKLY_RUNS = [
    _run(900 + i, conclusion="success", name=f"{prefix}{i}")
    for i, prefix in enumerate(cdr.WEEKLY_RUN_PREFIXES)
]


def _weekly_at(created_at):
    return [{**r, "created_at": created_at} for r in WEEKLY_RUNS]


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


def test_security_update_not_possible_is_failure():
    v = cdr.classify_log(SECURITY_LOG)
    assert v.severity == "failure"
    assert v.dependencies == ["minimatch"]
    assert "security_update_not_possible" in v.reason


def test_mixed_errors_are_failure_naming_every_dep():
    v = cdr.classify_log(MIXED_LOG)
    assert v.severity == "failure"
    assert v.dependencies == ["minimatch", "pillow"]


@pytest.mark.parametrize("error_type", BENIGN_TYPES)
def test_nothing_to_do_errors_alone_are_warning(error_type):
    v = cdr.classify_log(_benign_log(error_type))
    assert v.severity == "warning"
    assert v.dependencies == ["esbuild"]
    assert error_type in v.reason


def test_all_nothing_to_do_types_together_are_warning():
    log = "".join(_benign_log(t) for t in BENIGN_TYPES)
    assert cdr.classify_log(log).severity == "warning"


def test_nothing_to_do_error_mixed_with_another_is_failure_naming_only_the_other():
    v = cdr.classify_log(BENIGN_LOG + SINGLE_CRASH_LOG)
    assert v.severity == "failure"
    assert v.dependencies == ["pillow"]
    assert v.reason == "error types: unknown_error"


def test_nothing_to_do_errors_fail_when_the_log_announces_more_than_were_parsed():
    v = cdr.classify_log(_benign_log(BENIGN_TYPES[0], announced=2))
    assert v.severity == "failure"


def test_repeated_dependencies_and_types_are_deduplicated():
    v = cdr.classify_log(CRASH_LOG + CRASH_LOG)
    assert v.dependencies == ["pytest", "pytest-xdist", "ruff"]
    assert v.reason == "error types: unknown_error"


# ------------------------------------------------------------- sanitising


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("\x1b[1;31mred\x1b[0m", "red"),
        ("\x1b]8;;http://x\x07link\x1b]8;;\x1b\\", "link"),
        ("\x9b31mx", "x"),
        ("a\x1b(B\x1bcb", "ab"),
        ("a\x00\x08\x7fb\x1b", "ab"),
        ("one\r\ntwo\nthree\rfour", "one\ntwo\nthree\nfour"),
        ("x ##[error]y", "x ## [error]y"),
        ("#\x1b[0m#[error]y", "## [error]y"),
    ],
)
def test_clean_strips_escapes_controls_and_workflow_commands(raw, cleaned):
    assert cdr.clean(raw) == cleaned


def test_colour_wrapped_table_rows_are_still_parsed():
    log = SINGLE_CRASH_LOG.replace("| pillow ", "\x1b[31m| pillow\x1b[0m ")
    assert [(e.dependency, e.type) for e in cdr.parse_errors(log)] == [("pillow", "unknown_error")]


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
    assert findings[0].severity == "failure"


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_cancelled_or_timed_out_run_is_failure_without_reading_the_log(conclusion):
    def fetch(run):
        raise AssertionError("log must not be fetched")

    finding = cdr.check_runs([_run(4, conclusion=conclusion)], fetch)[0]
    assert finding.severity == "failure"
    assert finding.api_error is False
    assert "cancelled or timed out" in finding.reason


@pytest.mark.parametrize("conclusion", ["failure", "startup_failure", None])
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


def test_expected_weekly_prefixes_match_dependabot_config():
    api_ecosystem = {"pip": "pip", "npm": "npm_and_yarn"}
    config = yaml.safe_load((_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    expected = set()
    for entry in config["updates"]:
        if entry["schedule"]["interval"] == "weekly":
            directory = "/." if entry["directory"] == "/" else entry["directory"]
            ecosystem = api_ecosystem[entry["package-ecosystem"]]
            expected.add(f"{ecosystem} in {directory} - Update #")
    assert set(cdr.WEEKLY_RUN_PREFIXES) == expected


def test_missing_weekly_runs_ignores_security_group_and_unfinished_runs():
    pip, npm = cdr.WEEKLY_RUN_PREFIXES
    others = [
        _run(1, name="pip in /. for Pillow - Update #1"),
        _run(2, name="pip in / for setuptools, build - Update #2"),
        _run(3, name="npm_and_yarn in /viewer for @types/node, eslint - Update #3"),
        _run(4, name=f"{pip}4", status="in_progress", conclusion=None),
    ]
    both = [_run(5, name=f"{npm}5"), _run(6, name=f"{pip}6")]
    assert cdr.missing_weekly_runs(others, NOW) == [pip, npm]
    assert cdr.missing_weekly_runs([*others, both[0]], NOW) == [pip]
    assert cdr.missing_weekly_runs(both, NOW) == []


@pytest.mark.parametrize(
    ("now", "monday"),
    [
        (datetime(2026, 12, 23, 7, 0, tzinfo=UTC), 21),
        (datetime(2026, 12, 25, 7, 0, tzinfo=UTC), 21),
        (datetime(2026, 12, 21, 7, 0, tzinfo=UTC), 14),
        (datetime(2026, 12, 22, 7, 0, tzinfo=UTC), 14),
    ],
    ids=["wednesday", "friday", "monday", "tuesday"],
)
def test_checked_monday_is_the_latest_one_with_time_for_late_runs(now, monday):
    assert cdr.checked_monday(now) == datetime(2026, 12, monday, tzinfo=UTC)


@pytest.mark.parametrize(
    ("created_at", "present"),
    [
        ("2026-12-21T11:06:05Z", True),
        ("2026-12-22T07:27:00Z", True),
        ("2026-12-19T09:00:00Z", False),  # e.g. caused by a dependabot.yml change
        ("2026-12-15T07:27:00Z", False),
        ("not a date", False),
        ("", False),
        (None, False),
    ],
)
def test_weekly_run_counts_only_from_the_checked_monday(created_at, present):
    expected = [] if present else list(cdr.WEEKLY_RUN_PREFIXES)
    assert cdr.missing_weekly_runs(_weekly_at(created_at), WEDNESDAY_CHECK) == expected


def test_weekly_run_without_created_at_is_missing():
    runs = [{k: v for k, v in r.items() if k != "created_at"} for r in WEEKLY_RUNS]
    assert cdr.missing_weekly_runs(runs, WEDNESDAY_CHECK) == list(cdr.WEEKLY_RUN_PREFIXES)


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


def test_long_dependency_lists_are_truncated():
    deps = [f"dep-{chr(97 + i)}" for i in range(cdr.MAX_LISTED_DEPENDENCIES + 2)]
    finding = cdr.Finding(_run(9), "failure", deps, "r")
    for text in (cdr.render_annotation(finding, False), cdr.render_summary([finding], 1)):
        assert deps[cdr.MAX_LISTED_DEPENDENCIES - 1] in text
        assert deps[cdr.MAX_LISTED_DEPENDENCIES] not in text
        assert "(+2 more)" in text


def test_summary_counts_failures_warnings_and_missing_runs():
    findings = [
        cdr.Finding(_run(1), "failure"),
        cdr.Finding(_run(2), "failure"),
        cdr.Finding(_run(3), "warning"),
    ]
    md = cdr.render_summary(findings, total=7, missing=["pip in /. - Update #"])
    assert "7 update runs checked: 2 failed, 1 warning." in md
    assert "No weekly run completed: `pip in /. - Update #`" in md


def test_nothing_to_do_annotation_is_a_warning_that_does_not_claim_failure():
    finding = cdr.check_runs([_run(9)], lambda r: BENIGN_LOG)[0]
    line = cdr.render_annotation(finding, report_only=False)
    assert line.startswith("::warning::")
    assert "had nothing to do" in line
    assert "failed" not in line


# ------------------------------------------------------------------- main


class FakeGh:
    """Stands in for the `gh api` layer; records every call's args."""

    def __init__(
        self, runs, logs=None, list_error=None, log_error=None, weekly=WEEKLY_RUNS, jobs=None
    ):
        self.runs = [*runs, *weekly]
        self.logs = logs or {}
        self.jobs = jobs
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
            if self.jobs is not None:
                return self.jobs
            run_id = int(endpoint.split("/actions/runs/")[1].split("/")[0])
            return f"{run_id}00\n"
        if self.log_error:
            raise cdr.GhError(self.log_error)
        job_id = int(endpoint.split("/actions/jobs/")[1].split("/")[0])
        return self.logs[job_id // 100]


def _main(argv, gh, env=None, now=NOW):
    env = {"GITHUB_REPOSITORY": "o/r"} if env is None else env
    return cdr.main(argv, gh=gh, now=now, env=env)


def test_main_failure_exits_1_and_warning_exits_0(capsys):
    gh = FakeGh([_run(1), _run(2)], {1: CRASH_LOG, 2: BENIGN_LOG})
    assert _main([], gh) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "::warning::" in out

    gh = FakeGh([_run(2)], {2: BENIGN_LOG})
    assert _main([], gh) == 0


def test_main_security_update_not_possible_exits_1():
    assert _main([], FakeGh([_run(1)], {1: SECURITY_LOG})) == 1


def test_main_queries_dynamic_events_in_window_paginated_for_given_repo():
    gh = FakeGh([_run(1, conclusion="success")])
    assert _main(["--repo", "x/y", "--days", "6.5"], gh, env={}) == 0
    first = gh.calls[0]
    assert "--paginate" in first
    endpoint = next(a for a in first if a.startswith("repos/"))
    assert endpoint.startswith("repos/x/y/actions/runs?")
    assert "event=dynamic" in endpoint
    assert "2026-12-12T00%3A00%3A00Z" in endpoint


def test_main_default_window_is_seven_and_a_half_days():
    gh = FakeGh([])
    assert _main([], gh) == 0
    assert "2026-12-11T00%3A00%3A00Z" in "".join(gh.calls[0])


@pytest.mark.parametrize("days", ["0", "-0.5", "nan"])
def test_main_rejects_a_window_that_is_not_positive(days, capsys):
    gh = FakeGh([])
    assert _main([f"--days={days}"], gh) == 1
    assert gh.calls == []
    assert "::error::" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [[], ["--report-only"]])
def test_main_zero_dependabot_runs_is_an_error(argv, capsys):
    assert _main(argv, FakeGh([_run(1, path=GRAPH_PATH)], weekly=[])) == 1
    assert capsys.readouterr().out.count("::error::") == len(cdr.WEEKLY_RUN_PREFIXES)


@pytest.mark.parametrize("argv", [[], ["--report-only"]])
@pytest.mark.parametrize("absent", range(len(WEEKLY_RUNS)))
def test_main_one_missing_ecosystem_is_an_error_and_findings_still_print(argv, absent, capsys):
    weekly = [r for i, r in enumerate(WEEKLY_RUNS) if i != absent]
    assert _main(argv, FakeGh([_run(1)], {1: CRASH_LOG}, weekly=weekly)) == 1
    out = capsys.readouterr().out
    errors = [ln for ln in out.splitlines() if ln.startswith("::error::")]
    assert any(cdr.WEEKLY_RUN_PREFIXES[absent] in ln for ln in errors)
    assert "pytest" in out


@pytest.mark.parametrize("argv", [[], ["--report-only"]])
@pytest.mark.parametrize(
    "kwargs",
    [{"list_error": "HTTP 403"}, {"log_error": "HTTP 500"}, {"jobs": ""}],
    ids=["list", "log", "no-jobs"],
)
def test_main_api_error_is_an_error_even_report_only(argv, kwargs, capsys):
    assert _main(argv, FakeGh([_run(1)], **kwargs)) == 1
    assert "::error::" in capsys.readouterr().out


GOOD_MONDAY = _weekly_at("2026-12-21T11:06:05Z")


def _failed_at(created_at, name=cdr.WEEKLY_RUN_PREFIXES[0] + "1"):
    return {**_run(1, name=name), "created_at": created_at}


@pytest.mark.parametrize("created_at", ["2026-12-14T11:06:05Z", "2026-12-15T07:27:00Z"])
def test_main_failure_of_the_previous_week_is_not_reported_again(created_at, capsys):
    gh = FakeGh([_failed_at(created_at)], {1: CRASH_LOG}, weekly=GOOD_MONDAY)
    assert _main([], gh, now=WEDNESDAY_CHECK) == 0
    assert "2 update runs checked: 0 failed" in capsys.readouterr().out


def test_main_failure_between_two_checks_is_reported(capsys):
    failed = _failed_at("2026-12-18T10:38:19Z", "pip in /. for Pillow - Update #1")
    gh = FakeGh([failed], {1: CRASH_LOG}, weekly=GOOD_MONDAY)
    assert _main([], gh, now=WEDNESDAY_CHECK) == 1
    assert "pip in /. for Pillow" in capsys.readouterr().out


@pytest.mark.parametrize("created_at", ["not a date", None])
def test_main_failed_run_with_unusable_created_at_is_still_inspected(created_at, capsys):
    gh = FakeGh([_failed_at(created_at)], {1: CRASH_LOG}, weekly=GOOD_MONDAY)
    assert _main([], gh, now=WEDNESDAY_CHECK) == 1
    assert "pytest" in capsys.readouterr().out


def test_main_short_window_narrows_findings_but_not_the_weekly_check(capsys):
    gh = FakeGh([_failed_at("2026-12-21T11:06:05Z")], {1: CRASH_LOG}, weekly=GOOD_MONDAY)
    friday = datetime(2026, 12, 25, 7, 0, tzinfo=UTC)
    assert _main(["--days", "3"], gh, now=friday) == 0
    assert "2026-12-21T00%3A00%3A00Z" in "".join(gh.calls[0])
    assert "0 update runs checked" in capsys.readouterr().out


def test_main_missing_run_message_gives_the_cutoff_and_possible_causes(capsys):
    gh = FakeGh([], weekly=_weekly_at("2026-12-19T09:00:00Z"))
    assert _main(["--report-only"], gh, now=WEDNESDAY_CHECK) == 1
    errors = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("::error::")]
    assert len(errors) == len(cdr.WEEKLY_RUN_PREFIXES)
    for line in errors:
        assert "completed since 2026-12-21T00:00:00Z" in line
        assert "paused or disabled" in line
        assert "open-pull-requests-limit" in line


def test_main_cancelled_run_exits_1():
    assert _main([], FakeGh([_run(1, conclusion="cancelled")])) == 1


def test_main_output_carries_no_escapes_or_workflow_commands_from_api_or_log(capsys):
    run = _run(1, name="x\x1b[31m\n::error::forged ##[error]forged")
    gh = FakeGh([run], {1: SINGLE_CRASH_LOG.replace("pillow ", "a##[add-mask]b")})
    assert _main(["--report-only"], gh) == 0
    out = capsys.readouterr().out
    assert "add-mask" in out
    assert "\x1b" not in out
    assert "##[" not in out
    assert not any(ln.startswith("::error::") for ln in out.splitlines())


def test_report_only_help_names_what_still_fails(capsys):
    with pytest.raises(SystemExit):
        _main(["--help"], FakeGh([]))
    text = " ".join(capsys.readouterr().out.split())
    assert "API errors and missing weekly runs still fail" in text


# ------------------------------------------------------------ fetch layer


class LogErrorGh:
    """Fails the first log download with `message`, and the next with `retry_error` if set."""

    def __init__(self, message, retry_error=None):
        self.errors = [message, retry_error]
        self.log_calls = []

    def __call__(self, args):
        if args[1].endswith("/jobs"):
            return "100\n"
        self.log_calls.append(args)
        error = self.errors.pop(0)
        if error:
            raise cdr.GhError(error)
        return CRASH_LOG


ESCAPE_MESSAGE = (
    "gh exited 1: the response contains terminal escape sequences; "
    f"pass {ESCAPE_FLAG} to output it anyway"
)


def test_log_download_retries_once_with_the_flag_gh_asks_for():
    gh = LogErrorGh(ESCAPE_MESSAGE)
    assert cdr.fetch_run_log("o/r", 1, gh) == CRASH_LOG
    assert [ESCAPE_FLAG in call for call in gh.log_calls] == [False, True]


def test_log_download_does_not_retry_other_errors():
    gh = LogErrorGh("gh exited 1: HTTP 410")
    with pytest.raises(cdr.GhError, match="HTTP 410"):
        cdr.fetch_run_log("o/r", 1, gh)
    assert len(gh.log_calls) == 1


def test_log_download_propagates_a_failed_retry():
    gh = LogErrorGh(ESCAPE_MESSAGE, retry_error=f"unknown flag: {ESCAPE_FLAG}")
    with pytest.raises(cdr.GhError, match="unknown flag"):
        cdr.fetch_run_log("o/r", 1, gh)
    assert len(gh.log_calls) == 2


def test_run_gh_nonzero_exit_raises_with_cleaned_stderr(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 4, stdout="x", stderr="\x1b[31mHTTP 404\x1b[0m")

    monkeypatch.setattr(cdr.subprocess, "run", fake_run)
    with pytest.raises(cdr.GhError, match=r"^gh exited 4: HTTP 404$"):
        cdr.run_gh(["api", "x"])


@pytest.mark.parametrize(
    "error", [FileNotFoundError("no gh"), subprocess.TimeoutExpired(["gh"], 300)]
)
def test_run_gh_launch_failure_or_timeout_raises_gh_error(monkeypatch, error):
    def fake_run(cmd, **kwargs):
        raise error

    monkeypatch.setattr(cdr.subprocess, "run", fake_run)
    with pytest.raises(cdr.GhError, match="gh failed to run"):
        cdr.run_gh(["api", "x"])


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
