"""Unit tests for Phase 5 WeeklySummaryGenerator and CLI."""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from automation.progress_tracker import ProgressTracker, StorageError, ValidationError
from automation.weekly_summary import (
    SummaryExistsError,
    SummaryWriteError,
    WeeklySummaryGenerator,
    main,
)


def _setup(tmp_path: Path) -> tuple[ProgressTracker, WeeklySummaryGenerator]:
    tracker = ProgressTracker(storage_path=tmp_path / "learning_log.json")
    generator = WeeklySummaryGenerator(
        tracker=tracker,
        reports_dir=tmp_path / "reports" / "weekly",
        tzinfo=ZoneInfo("UTC"),
    )
    return tracker, generator


def _seed_week(tracker: ProgressTracker) -> None:
    """Seed genuine-style entries across week 2026-12-21 (Mon) to 2026-12-27 (Sun)."""
    # Outside week (previous Sunday) - must be excluded
    tracker.add_entry(
        entry_date="2026-12-20",
        title="Outside previous week",
        category="Learning",
        technologies=["Rust"],
        status="Completed",
        time_spent_minutes=60,
        project="other-repo",
    )
    # Inside week
    tracker.add_entry(
        entry_date="2026-12-21",
        title="Initialize project structure",
        description="Created base package layout.",
        category="Project Development",
        technologies=["Python", "Git"],
        status="Completed",
        time_spent_minutes=45,
        project="github-activity-automation",
    )
    tracker.add_entry(
        entry_date="2026-12-23",
        title="Build config validator",
        description="Added dotenv loading and validation.",
        category="Coding",
        technologies=["python", "python-dotenv"],
        status="Completed",
        time_spent_minutes=90,
        project="github-activity-automation",
    )
    tracker.add_entry(
        entry_date="2026-12-25",
        title="Refine weekly parser",
        description="Reviewing edge cases.",
        category="Coding",
        technologies=["Python", "Pytest"],
        status="In Progress",
        time_spent_minutes=30,
        project="github-activity-automation",
    )
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Document CLI commands",
        description="Draft usage section.",
        category="Documentation",
        technologies=["Markdown"],
        status="Planned",
        time_spent_minutes=15,
        project="docs-site",
    )
    # Outside week (next Monday) - must be excluded
    tracker.add_entry(
        entry_date="2026-12-28",
        title="Outside next week",
        category="Testing",
        technologies=["Docker"],
        status="Completed",
        time_spent_minutes=120,
        project="future-repo",
    )


def test_weekly_retrieval_and_monday_to_sunday_filtering(tmp_path: Path) -> None:
    """Activities outside Monday-Sunday are excluded; mid-week input aligns cleanly."""
    tracker, generator = _setup(tmp_path)
    _seed_week(tracker)

    from_monday = generator.get_weekly_activities("2026-12-21")
    from_wednesday = generator.get_weekly_activities("2026-12-23")

    titles = [entry["title"] for entry in from_monday]
    assert titles == [
        "Initialize project structure",
        "Build config validator",
        "Refine weekly parser",
        "Document CLI commands",
    ]
    assert from_wednesday == from_monday
    assert "Outside previous week" not in titles
    assert "Outside next week" not in titles


def test_statistics_completion_rate_and_aggregations(tmp_path: Path) -> None:
    """Weekly statistics accurately aggregate statuses, categories, tech, and projects."""
    tracker, generator = _setup(tmp_path)
    _seed_week(tracker)

    activities = generator.get_weekly_activities("2026-12-21")
    stats = generator.calculate_weekly_statistics(activities, "2026-12-21", "2026-12-27")

    assert stats["total_activities"] == 4
    assert stats["completed_count"] == 2
    assert stats["in_progress_count"] == 1
    assert stats["planned_count"] == 1
    assert stats["total_time_minutes"] == 180
    assert stats["total_time_hours"] == 3.0
    assert stats["completion_rate"] == 50.0
    assert stats["active_days"] == 4
    assert stats["total_days_in_range"] == 7
    assert stats["categories"] == {
        "Coding": 2,
        "Documentation": 1,
        "Project Development": 1,
    }
    assert dict(stats["technologies"]) == {
        "Python": 3,
        "Git": 1,
        "Markdown": 1,
        "Pytest": 1,
        "python-dotenv": 1,
    }
    assert stats["projects"] == ["docs-site", "github-activity-automation"]


def test_daily_breakdown_includes_all_seven_days_with_zeros(tmp_path: Path) -> None:
    """Daily breakdown always emits all 7 days, including days with zero activities."""
    tracker, generator = _setup(tmp_path)
    _seed_week(tracker)

    activities = generator.get_weekly_activities("2026-12-21")
    breakdown = generator.get_daily_breakdown(activities, "2026-12-21", "2026-12-27")

    assert len(breakdown) == 7
    assert breakdown[0] == {
        "date": "2026-12-21",
        "day_name": "Monday",
        "total_activities": 1,
        "completed_count": 1,
        "time_spent_minutes": 45,
    }
    # Tuesday 2026-12-22 has no recorded activities
    assert breakdown[1] == {
        "date": "2026-12-22",
        "day_name": "Tuesday",
        "total_activities": 0,
        "completed_count": 0,
        "time_spent_minutes": 0,
    }
    assert breakdown[6]["date"] == "2026-12-27"
    assert breakdown[6]["day_name"] == "Sunday"


def test_markdown_format_and_sections(tmp_path: Path) -> None:
    """Formatted report includes all 9 numbered sections and exact weekly data."""
    tracker, generator = _setup(tmp_path)
    _seed_week(tracker)

    markdown = generator.preview_summary("2026-12-21")
    expected_headers = [
        "# Weekly Progress Report",
        "**Week:** 2026-12-21 to 2026-12-27",
        "## 1. Weekly Overview",
        "## 2. Daily Activity Breakdown",
        "| Day | Activities | Completed | Time Spent |",
        "## 3. Activities Completed",
        "## 4. Work In Progress",
        "## 5. Planned Activities",
        "## 6. Categories Covered",
        "## 7. Technologies Used",
        "## 8. Projects Worked On",
        "## 9. Weekly Summary",
    ]
    for header in expected_headers:
        assert header in markdown

    assert "Monday (2026-12-21)" in markdown
    assert "Tuesday (2026-12-22) | 0 | 0 | 0 min" in markdown
    assert "180 min (3 hrs)" in markdown
    assert "Completion rate: 50.0%" in markdown
    assert "Outside previous week" not in markdown
    assert "Outside next week" not in markdown


def test_empty_week_report_is_honest(tmp_path: Path) -> None:
    """Empty week generates an honest report with zero fabricated achievements."""
    _, generator = _setup(tmp_path)

    markdown = generator.preview_summary("2026-12-21")
    assert "**Week:** 2026-12-21 to 2026-12-27" in markdown
    assert "Total activities: 0" in markdown
    assert "Active days: 0 of 7" in markdown
    assert "Completion rate: 0.0%" in markdown
    assert "No completed activities recorded." in markdown
    assert "No in-progress activities recorded." in markdown
    assert "No planned activities recorded." in markdown
    assert "No genuine activities were recorded between 2026-12-21 and 2026-12-27." in markdown


def test_custom_date_range_support_and_validation(tmp_path: Path) -> None:
    """Custom start/end ranges work cleanly and invalid ranges raise ValidationError."""
    tracker, generator = _setup(tmp_path)
    _seed_week(tracker)

    activities = generator.get_weekly_activities("2026-12-21", end_date="2026-12-23")
    assert [item["date"] for item in activities] == ["2026-12-21", "2026-12-23"]

    with pytest.raises(ValidationError, match="after end_date"):
        generator.get_weekly_activities("2026-12-27", end_date="2026-12-21")

    with pytest.raises(ValidationError, match="without week_start"):
        generator.get_weekly_activities(None, end_date="2026-12-27")

    with pytest.raises(ValidationError):
        generator.preview_summary("21-12-2026")


def test_save_summary_overwrite_protection_and_atomic_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """File creation protects existing summaries, supports overwrite, and writes atomically."""
    tracker, generator = _setup(tmp_path)
    tracker.add_entry(
        entry_date="2026-12-21",
        title="Initial weekly task",
        category="Coding",
        time_spent_minutes=30,
    )

    path = generator.generate_summary("2026-12-21")
    assert path == tmp_path / "reports" / "weekly" / "2026-12-21_to_2026-12-27.md"
    assert path.is_file()
    initial_text = path.read_text(encoding="utf-8")
    assert list(generator.reports_dir.glob("*.tmp")) == []

    tracker.add_entry(
        entry_date="2026-12-22",
        title="Second weekly task",
        category="Testing",
        time_spent_minutes=20,
    )

    with pytest.raises(SummaryExistsError, match="already exists"):
        generator.generate_summary("2026-12-21")
    assert path.read_text(encoding="utf-8") == initial_text

    # Explicit overwrite succeeds
    generator.generate_summary("2026-12-21", overwrite=True)
    updated_text = path.read_text(encoding="utf-8")
    assert "Initial weekly task" in updated_text
    assert "Second weekly task" in updated_text

    # Simulate permission error during atomic replace
    def fail_replace(src: object, dst: object) -> None:
        raise PermissionError("Access denied")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(SummaryWriteError, match="Permission denied"):
        generator.save_summary("2026-12-21", "2026-12-27", "# Overwrite", overwrite=True)

    assert list(generator.reports_dir.glob("*.tmp")) == []
    assert path.read_text(encoding="utf-8") == updated_text


def test_missing_log_and_corrupted_json_handling(tmp_path: Path) -> None:
    """Missing log produces an honest empty summary; corrupted JSON raises StorageError."""
    tracker, generator = _setup(tmp_path)
    assert not tracker.storage_path.exists()

    summary_path = generator.generate_summary("2026-12-21")
    assert summary_path.is_file()
    assert "Total activities: 0" in summary_path.read_text(encoding="utf-8")

    tracker.storage_path.write_text("{bad json!!!", encoding="utf-8")
    with pytest.raises(StorageError, match="Corrupted JSON"):
        generator.preview_summary("2026-12-21")


def test_cli_generate_preview_overwrite_list_and_arg_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI commands work end-to-end and reject conflicting date flags."""
    log_file = tmp_path / "learning_log.json"
    out_dir = tmp_path / "weekly"

    tracker = ProgressTracker(storage_path=log_file)
    _seed_week(tracker)

    rc_preview = main(
        [
            "--log-file", str(log_file),
            "--output-dir", str(out_dir),
            "preview",
            "--week-start", "2026-12-21",
        ]
    )
    assert rc_preview == 0
    assert "Build config validator" in capsys.readouterr().out

    rc_gen = main(
        [
            "--log-file", str(log_file),
            "--output-dir", str(out_dir),
            "generate",
            "--week-start", "2026-12-21",
        ]
    )
    assert rc_gen == 0
    assert "Weekly summary saved:" in capsys.readouterr().out

    # Duplicate generate without --overwrite fails cleanly
    rc_dup = main(
        [
            "--log-file", str(log_file),
            "--output-dir", str(out_dir),
            "generate",
            "--week-start", "2026-12-21",
        ]
    )
    assert rc_dup == 1
    assert "already exists" in capsys.readouterr().err

    # Explicit --overwrite succeeds
    rc_over = main(
        [
            "--log-file", str(log_file),
            "--output-dir", str(out_dir),
            "generate",
            "--week-start", "2026-12-21",
            "--overwrite",
        ]
    )
    assert rc_over == 0
    assert "Weekly summary saved:" in capsys.readouterr().out

    # List displays saved report
    rc_list = main(
        ["--log-file", str(log_file), "--output-dir", str(out_dir), "list"]
    )
    assert rc_list == 0
    assert "2026-12-21_to_2026-12-27.md" in capsys.readouterr().out

    # Conflicting flags fail cleanly
    rc_conflict = main(
        [
            "--log-file", str(log_file),
            "--output-dir", str(out_dir),
            "preview",
            "--week-start", "2026-12-21",
            "--start-date", "2026-12-21",
            "--end-date", "2026-12-27",
        ]
    )
    assert rc_conflict == 1
    assert "Do not combine" in capsys.readouterr().err
