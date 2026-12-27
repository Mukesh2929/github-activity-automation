"""Validation tests for Phase 8 GitHub Actions workflow files.

Uses only the Python standard library (no PyYAML dependency required) to verify
workflow structure, syntax hygiene, schedules, permissions, least-privilege
security settings, artifact uploads, and compatibility with existing CLI tools.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from automation.daily_report import DailyReportGenerator
from automation.progress_tracker import ProgressTracker
from automation.weekly_summary import WeeklySummaryGenerator

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
DAILY_WORKFLOW = WORKFLOWS_DIR / "daily-automation.yml"
WEEKLY_WORKFLOW = WORKFLOWS_DIR / "weekly-summary.yml"


def _check_basic_yaml_hygiene(text: str) -> None:
    """Verify valid indentation (no tabs, even spaces) and clean line endings."""
    assert text.strip(), "Workflow file must not be empty."
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        assert "\t" not in line, f"Tab character found at line {line_no}: {line!r}"
        if line.strip() and not line.lstrip().startswith("#"):
            leading_spaces = len(line) - len(line.lstrip(" "))
            assert leading_spaces % 2 == 0, (
                f"Odd indentation ({leading_spaces} spaces) at line {line_no}: {line!r}"
            )


def _check_security_baseline(text: str) -> None:
    """Ensure least-privilege permissions and no unsafe Git/secret operations."""
    assert "permissions:\n  contents: read" in text
    assert "contents: write" not in text
    assert "write-all" not in text
    assert "persist-credentials: false" in text
    assert "git push" not in text
    assert "git commit" not in text
    assert "--force" not in text
    assert ".venv" not in text
    assert "echo ${{ secrets" not in text
    assert "GITHUB_TOKEN" not in text
    assert "timeout-minutes:" in text
    assert "concurrency:" in text
    assert "cancel-in-progress: false" in text
    assert "runs-on: ubuntu-latest" in text
    assert "actions/checkout@v4" in text
    assert "actions/setup-python@v5" in text
    assert "actions/upload-artifact@v4" in text
    assert "retention-days: 30" in text
    assert "if-no-files-found: error" in text
    assert "TIMEZONE: Asia/Kolkata" in text
    assert 'AUTO_PUSH: "false"' in text
    assert "python -m pytest -v" in text
    assert "requirements.txt" in text
    # Prevent uploading .env or logs as artifacts
    assert "path: .env" not in text
    assert "path: logs" not in text


def test_workflow_files_exist_and_have_valid_yaml_hygiene() -> None:
    assert DAILY_WORKFLOW.is_file()
    assert WEEKLY_WORKFLOW.is_file()

    _check_basic_yaml_hygiene(DAILY_WORKFLOW.read_text(encoding="utf-8"))
    _check_basic_yaml_hygiene(WEEKLY_WORKFLOW.read_text(encoding="utf-8"))


def test_daily_workflow_configuration_and_security() -> None:
    text = DAILY_WORKFLOW.read_text(encoding="utf-8")
    _check_security_baseline(text)

    assert "name: Daily Activity Automation" in text
    assert '- cron: "20 18 * * *"' in text
    assert "workflow_dispatch:" in text
    assert "automation.daily_report" in text
    assert '"generate"' in text
    assert "path: reports/daily/${{ steps.report.outputs.report_file }}" in text
    assert "name: daily-report-${{ steps.report.outputs.report_date }}" in text

    # Ensure tests execute BEFORE report generation
    assert text.index("python -m pytest -v") < text.index("automation.daily_report")


def test_weekly_workflow_configuration_and_security() -> None:
    text = WEEKLY_WORKFLOW.read_text(encoding="utf-8")
    _check_security_baseline(text)

    assert "name: Weekly Summary Automation" in text
    assert '- cron: "20 18 * * 0"' in text
    assert "workflow_dispatch:" in text
    assert "automation.weekly_summary" in text
    assert '"generate"' in text
    assert "path: reports/weekly/${{ steps.report.outputs.report_file }}" in text
    assert "name: weekly-summary-${{ steps.report.outputs.week_range }}" in text

    # Ensure tests execute BEFORE summary generation
    assert text.index("python -m pytest -v") < text.index("automation.weekly_summary")


def test_cron_schedules_match_ist_late_night_window() -> None:
    """18:20 UTC corresponds to 23:50 IST (same calendar day in Asia/Kolkata)."""
    ist = ZoneInfo("Asia/Kolkata")
    utc_run = datetime(2026, 12, 27, 18, 20, tzinfo=timezone.utc)
    ist_run = utc_run.astimezone(ist)

    assert utc_run.weekday() == 6  # Sunday in UTC (cron day-of-week 0)
    assert ist_run.weekday() == 6  # Sunday in IST
    assert ist_run.hour == 23
    assert ist_run.minute == 50
    assert ist_run.date() == date(2026, 12, 27)

    # Confirm Monday-to-Sunday window when executed on Sunday 23:50 IST
    monday = ist_run.date() - timedelta(days=ist_run.date().weekday())
    sunday = monday + timedelta(days=6)
    assert monday == date(2026, 12, 21)
    assert sunday == date(2026, 12, 27)


def test_workflow_inputs_not_interpolated_directly_in_run_blocks() -> None:
    """Ensure manual dispatch inputs pass through env vars to avoid script injection."""
    for workflow in (DAILY_WORKFLOW, WEEKLY_WORKFLOW):
        text = workflow.read_text(encoding="utf-8")
        run_lines = [
            line
            for line in text.splitlines()
            if "INPUT_" not in line and "${{ inputs." in line
        ]
        assert run_lines == [], f"Unsafe direct input interpolation in {workflow.name}: {run_lines}"


def test_pinned_action_references() -> None:
    """Verify every 'uses:' directive specifies an explicit version tag or SHA."""
    uses_pattern = re.compile(r"uses:\s*([^\s]+)")
    for workflow in (DAILY_WORKFLOW, WEEKLY_WORKFLOW):
        text = workflow.read_text(encoding="utf-8")
        refs = uses_pattern.findall(text)
        assert refs, f"No actions found in {workflow.name}"
        for ref in refs:
            assert "@" in ref, f"Unpinned action reference in {workflow.name}: {ref}"


def test_empty_log_produces_honest_daily_and_weekly_artifacts(tmp_path: Path) -> None:
    """Simulate workflow execution against an empty log in Asia/Kolkata timezone."""
    tracker = ProgressTracker(storage_path=tmp_path / "learning_log.json")
    ist = ZoneInfo("Asia/Kolkata")

    daily_gen = DailyReportGenerator(
        tracker=tracker,
        reports_dir=tmp_path / "reports" / "daily",
        tzinfo=ist,
    )
    daily_path = daily_gen.generate_report("2026-12-27")
    assert daily_path.name == "2026-12-27.md"
    assert "No activities were recorded for this date." in daily_path.read_text(encoding="utf-8")

    weekly_gen = WeeklySummaryGenerator(
        tracker=tracker,
        reports_dir=tmp_path / "reports" / "weekly",
        tzinfo=ist,
    )
    weekly_path = weekly_gen.generate_summary("2026-12-27")
    assert weekly_path.name == "2026-12-21_to_2026-12-27.md"
    assert "Total activities: 0" in weekly_path.read_text(encoding="utf-8")
