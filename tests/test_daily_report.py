"""Unit tests for Phase 4 DailyReportGenerator and CLI."""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from automation.daily_report import (
    DailyReportGenerator,
    ReportExistsError,
    ReportWriteError,
    main,
)
from automation.progress_tracker import ProgressTracker, StorageError, ValidationError


def _setup(tmp_path: Path) -> tuple[ProgressTracker, DailyReportGenerator]:
    tracker = ProgressTracker(storage_path=tmp_path / "learning_log.json")
    generator = DailyReportGenerator(
        tracker=tracker,
        reports_dir=tmp_path / "reports" / "daily",
        tzinfo=ZoneInfo("UTC"),
    )
    return tracker, generator


def test_empty_activity_report_is_honest(tmp_path: Path) -> None:
    """No recorded activities produces an honest report without fabricated data."""
    _, generator = _setup(tmp_path)

    content = generator.preview_report("2026-12-27")
    assert "# Daily Progress Report" in content
    assert "Date: 2026-12-27" in content
    assert "Total activities: 0" in content
    assert "No activities were recorded for this date." in content
    assert "None recorded" in content
    assert "No genuine activities were recorded on 2026-12-27." in content


def test_multiple_activities_statistics_and_markdown(tmp_path: Path) -> None:
    """Report accurately summarizes multiple entries across statuses and categories."""
    tracker, generator = _setup(tmp_path)
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Build daily generator | core",
        description="Implemented Markdown formatting and atomic writes.",
        category="Project Development",
        technologies=["Python", "Markdown"],
        status="Completed",
        time_spent_minutes=90,
        project="github-activity-automation",
    )
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Write unit tests",
        description="Cover edge cases and overwrite safety.",
        category="Testing",
        technologies=["python", "Pytest"],
        status="In Progress",
        time_spent_minutes=45,
        project="github-activity-automation",
    )
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Outline weekly report",
        description="",
        category="Documentation",
        technologies=[],
        status="Planned",
        time_spent_minutes=15,
        project="docs-hub",
    )
    # Different date must be excluded.
    tracker.add_entry(
        entry_date="2026-12-26",
        title="Previous day entry",
        category="Learning",
        time_spent_minutes=60,
    )

    activities = generator.get_daily_activities("2026-12-27")
    assert len(activities) == 3

    stats = generator.calculate_daily_statistics(activities)
    assert stats["total_activities"] == 3
    assert stats["completed_count"] == 1
    assert stats["in_progress_count"] == 1
    assert stats["planned_count"] == 1
    assert stats["total_time_minutes"] == 150
    assert stats["total_time_hours"] == 2.5
    assert stats["completion_rate"] == 33.3
    assert stats["projects"] == ["docs-hub", "github-activity-automation"]

    markdown = generator.format_markdown("2026-12-27", activities, stats)
    assert "| Task | Category | Status | Time |" in markdown
    assert r"Build daily generator \| core" in markdown
    assert "Total activities: 3" in markdown
    assert "Completed tasks: 1" in markdown
    assert "In-progress tasks: 1" in markdown
    assert "Planned tasks: 1" in markdown
    assert "150 min (2h 30m)" in markdown
    assert "Python (2 activities)" in markdown
    assert "Pytest (1 activity)" in markdown
    assert "Markdown (1 activity)" in markdown
    assert "github-activity-automation" in markdown
    assert "docs-hub" in markdown
    assert "Previous day entry" not in markdown
    assert "Description: No description provided." in markdown


def test_save_report_creates_directories_and_protects_existing(tmp_path: Path) -> None:
    """Report creation makes missing dirs and blocks accidental overwrites."""
    tracker, generator = _setup(tmp_path)
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Initial task",
        category="Coding",
        time_spent_minutes=30,
    )

    path = generator.generate_report("2026-12-27")
    assert path == tmp_path / "reports" / "daily" / "2026-12-27.md"
    assert path.is_file()
    first_content = path.read_text(encoding="utf-8")
    assert "Initial task" in first_content

    tracker.add_entry(
        entry_date="2026-12-27",
        title="Second task",
        category="Testing",
        time_spent_minutes=20,
    )

    with pytest.raises(ReportExistsError, match="already exists"):
        generator.generate_report("2026-12-27")

    # Original file must remain intact.
    assert path.read_text(encoding="utf-8") == first_content

    # Explicit overwrite replaces content cleanly.
    generator.generate_report("2026-12-27", overwrite=True)
    updated_content = path.read_text(encoding="utf-8")
    assert "Initial task" in updated_content
    assert "Second task" in updated_content


def test_atomic_write_and_permission_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Atomic write leaves no temp files and preserves existing report on failure."""
    _, generator = _setup(tmp_path)
    original_path = generator.generate_report("2026-12-27")
    original_text = original_path.read_text(encoding="utf-8")

    assert list(generator.reports_dir.glob("*.tmp")) == []

    def fail_replace(src: object, dst: object) -> None:
        raise PermissionError("Access denied")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(ReportWriteError, match="Permission denied"):
        generator.save_report("2026-12-27", "# Updated", overwrite=True)

    assert list(generator.reports_dir.glob("*.tmp")) == []
    assert original_path.read_text(encoding="utf-8") == original_text


def test_invalid_date_and_corrupted_json_handling(tmp_path: Path) -> None:
    """Invalid dates raise ValidationError; corrupted JSON raises StorageError."""
    tracker, generator = _setup(tmp_path)

    with pytest.raises(ValidationError):
        generator.generate_report("27-12-2026")

    tracker.storage_path.write_text("{corrupted json", encoding="utf-8")
    with pytest.raises(StorageError, match="Corrupted JSON"):
        generator.generate_report("2026-12-27")


def test_missing_learning_log_generates_honest_empty_report(tmp_path: Path) -> None:
    """Missing learning_log.json does not crash; it produces an honest empty report."""
    tracker, generator = _setup(tmp_path)
    assert not tracker.storage_path.exists()

    report_path = generator.generate_report("2026-12-27")
    assert report_path.is_file()
    assert "No activities were recorded for this date." in report_path.read_text(encoding="utf-8")


def test_cli_generate_preview_overwrite_and_list(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI commands work end-to-end against isolated paths."""
    log_file = tmp_path / "learning_log.json"
    out_dir = tmp_path / "daily"

    tracker = ProgressTracker(storage_path=log_file)
    tracker.add_entry(
        entry_date="2026-12-27",
        title="CLI report task",
        category="Coding",
        technologies=["Python"],
        time_spent_minutes=40,
    )

    rc_preview = main(
        ["--log-file", str(log_file), "--output-dir", str(out_dir), "preview", "--date", "2026-12-27"]
    )
    assert rc_preview == 0
    assert "CLI report task" in capsys.readouterr().out

    rc_gen = main(
        ["--log-file", str(log_file), "--output-dir", str(out_dir), "generate", "--date", "2026-12-27"]
    )
    assert rc_gen == 0
    assert "Daily report saved:" in capsys.readouterr().out

    # Second generate without --overwrite fails cleanly.
    rc_dup = main(
        ["--log-file", str(log_file), "--output-dir", str(out_dir), "generate", "--date", "2026-12-27"]
    )
    assert rc_dup == 1
    assert "already exists" in capsys.readouterr().err

    # With --overwrite succeeds.
    rc_over = main(
        [
            "--log-file",
            str(log_file),
            "--output-dir",
            str(out_dir),
            "generate",
            "--date",
            "2026-12-27",
            "--overwrite",
        ]
    )
    assert rc_over == 0
    assert "Daily report saved:" in capsys.readouterr().out

    rc_list = main(
        ["--log-file", str(log_file), "--output-dir", str(out_dir), "list"]
    )
    assert rc_list == 0
    assert "2026-12-27.md" in capsys.readouterr().out
