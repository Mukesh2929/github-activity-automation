"""Unit tests for Phase 3 ProgressTracker and CLI."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pytest

from automation.progress_tracker import (
    ALLOWED_CATEGORIES,
    SCHEMA_VERSION,
    DuplicateEntryError,
    EntryNotFoundError,
    ProgressTracker,
    StorageError,
    ValidationError,
    main,
)


def _make_tracker(tmp_path: Path) -> ProgressTracker:
    return ProgressTracker(storage_path=tmp_path / "learning_log.json")


def test_add_and_read_entry(tmp_path: Path) -> None:
    """Adding an entry persists it with the expected schema and normalized fields."""
    tracker = _make_tracker(tmp_path)

    entry = tracker.add_entry(
        entry_date="2026-12-27",
        title="  Implement ProgressTracker  ",
        description="Built CRUD operations and atomic JSON writes.",
        category="project development",
        technologies=["Python", "python", "JSON", "  Pytest  "],
        status="completed",
        time_spent_minutes=90,
        project="  github-activity-automation  ",
    )

    assert entry["id"].startswith("act-")
    assert entry["date"] == "2026-12-27"
    assert entry["title"] == "Implement ProgressTracker"
    assert entry["category"] == "Project Development"
    assert entry["technologies"] == ["Python", "JSON", "Pytest"]
    assert entry["status"] == "Completed"
    assert entry["time_spent_minutes"] == 90
    assert entry["project"] == "github-activity-automation"

    raw = json.loads((tmp_path / "learning_log.json").read_text(encoding="utf-8"))
    assert raw["schema_version"] == SCHEMA_VERSION
    assert len(raw["entries"]) == 1

    fetched = tracker.get_entry_by_id(entry["id"])
    assert fetched == entry
    assert tracker.get_entry_by_id("act-doesnotexist") is None


def test_update_entry(tmp_path: Path) -> None:
    """Updating an entry modifies requested fields while preserving ID and created_at."""
    tracker = _make_tracker(tmp_path)
    created = tracker.add_entry(
        entry_date="2026-12-27",
        title="Write unit tests",
        category="Testing",
        technologies=["Pytest"],
        status="In Progress",
        time_spent_minutes=30,
        project="demo",
    )

    updated = tracker.update_entry(
        created["id"],
        status="completed",
        time_spent_minutes=60,
        technologies=["Pytest", "Python"],
    )

    assert updated["id"] == created["id"]
    assert updated["created_at"] == created["created_at"]
    assert updated["status"] == "Completed"
    assert updated["time_spent_minutes"] == 60
    assert updated["technologies"] == ["Pytest", "Python"]

    with pytest.raises(EntryNotFoundError):
        tracker.update_entry("act-missing", status="Completed")

    with pytest.raises(ValidationError, match="Cannot update"):
        tracker.update_entry(created["id"], id="act-hacked")


def test_delete_entry(tmp_path: Path) -> None:
    """Deleting removes only the target entry and raises when ID does not exist."""
    tracker = _make_tracker(tmp_path)
    first = tracker.add_entry(
        entry_date="2026-12-26",
        title="Study dataclasses",
        category="Learning",
    )
    second = tracker.add_entry(
        entry_date="2026-12-27",
        title="Refactor parser",
        category="Coding",
    )

    deleted = tracker.delete_entry(first["id"])
    assert deleted["id"] == first["id"]

    remaining = tracker.get_all_entries()
    assert len(remaining) == 1
    assert remaining[0]["id"] == second["id"]

    with pytest.raises(EntryNotFoundError):
        tracker.delete_entry(first["id"])


def test_duplicate_prevention_strategy(tmp_path: Path) -> None:
    """Exact logical duplicates fail, while same date or tech alone is allowed."""
    tracker = _make_tracker(tmp_path)
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Build config validator",
        category="Coding",
        technologies=["Python"],
        project="tracker",
    )

    # Same logical entry with different casing/spacing must be rejected.
    with pytest.raises(DuplicateEntryError):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="  build   config validator  ",
            category="coding",
            technologies=["Python"],
            project="Tracker",
        )

    # Different title on same date with same tech and project is allowed.
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Write config tests",
        category="Coding",
        technologies=["Python"],
        project="tracker",
    )

    # Same title on a different date is allowed.
    tracker.add_entry(
        entry_date="2026-12-28",
        title="Build config validator",
        category="Coding",
        technologies=["Python"],
        project="tracker",
    )

    # Same title/date on a different project is allowed.
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Build config validator",
        category="Coding",
        technologies=["Python"],
        project="other-project",
    )

    assert len(tracker.get_all_entries()) == 4


def test_update_cannot_create_duplicate(tmp_path: Path) -> None:
    """Updating one entry so it collides with another raises DuplicateEntryError."""
    tracker = _make_tracker(tmp_path)
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Task A",
        category="Coding",
        project="app",
    )
    second = tracker.add_entry(
        entry_date="2026-12-27",
        title="Task B",
        category="Coding",
        project="app",
    )

    with pytest.raises(DuplicateEntryError):
        tracker.update_entry(second["id"], title="Task A")


@pytest.mark.parametrize("bad_title", ["", "   ", "\n\t"])
def test_invalid_title_rejected(tmp_path: Path, bad_title: str) -> None:
    tracker = _make_tracker(tmp_path)
    with pytest.raises(ValidationError, match="title"):
        tracker.add_entry(entry_date="2026-12-27", title=bad_title, category="Coding")


@pytest.mark.parametrize("bad_date", ["27-12-2026", "2026/12/27", "2026-02-30", "invalid", "2026-1-5"])
def test_invalid_date_rejected(tmp_path: Path, bad_date: str) -> None:
    tracker = _make_tracker(tmp_path)
    with pytest.raises(ValidationError, match="date"):
        tracker.add_entry(entry_date=bad_date, title="Valid task", category="Coding")


@pytest.mark.parametrize("bad_time", [-1, -45, 12.5, True, "30"])
def test_invalid_time_rejected(tmp_path: Path, bad_time: object) -> None:
    tracker = _make_tracker(tmp_path)
    with pytest.raises(ValidationError, match="time_spent_minutes"):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="Valid task",
            category="Coding",
            time_spent_minutes=bad_time,  # type: ignore[arg-type]
        )


def test_invalid_category_status_and_technologies(tmp_path: Path) -> None:
    tracker = _make_tracker(tmp_path)

    with pytest.raises(ValidationError, match="category"):
        tracker.add_entry(entry_date="2026-12-27", title="Task", category="Gaming")

    with pytest.raises(ValidationError, match="status"):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="Task",
            category="Coding",
            status="Abandoned",
        )

    with pytest.raises(ValidationError, match="list"):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="Task",
            category="Coding",
            technologies="Python",  # type: ignore[arg-type]
        )

    with pytest.raises(ValidationError, match="empty"):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="Task",
            category="Coding",
            technologies=["Python", "   "],
        )

    with pytest.raises(ValidationError, match="technology"):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="Task",
            category="Coding",
            technologies=[123],  # type: ignore[list-item]
        )


def test_all_allowed_categories_accepted(tmp_path: Path) -> None:
    tracker = _make_tracker(tmp_path)
    for idx, category in enumerate(ALLOWED_CATEGORIES):
        entry = tracker.add_entry(
            entry_date="2026-12-27",
            title=f"Activity {idx}",
            category=category,
        )
        assert entry["category"] == category


def test_date_and_range_filtering(tmp_path: Path) -> None:
    tracker = _make_tracker(tmp_path)
    tracker.add_entry(entry_date="2026-12-20", title="Day 20", category="Learning")
    tracker.add_entry(entry_date="2026-12-25", title="Day 25", category="Coding")
    tracker.add_entry(entry_date="2026-12-27", title="Day 27", category="Testing")

    on_25 = tracker.get_entries_by_date(date(2026, 12, 25))
    assert [item["title"] for item in on_25] == ["Day 25"]

    in_range = tracker.get_entries_by_date_range("2026-12-20", "2026-12-25")
    assert [item["title"] for item in in_range] == ["Day 20", "Day 25"]

    with pytest.raises(ValidationError, match="start_date"):
        tracker.get_entries_by_date_range("2026-12-27", "2026-12-20")


def test_statistics_calculation(tmp_path: Path) -> None:
    tracker = _make_tracker(tmp_path)
    tracker.add_entry(
        entry_date="2026-12-26",
        title="Learn zoneinfo",
        category="Learning",
        technologies=["Python", "tzdata"],
        status="Completed",
        time_spent_minutes=45,
        project="activity-bot",
    )
    tracker.add_entry(
        entry_date="2026-12-27",
        title="Fix edge case",
        category="Bug Fixing",
        technologies=["python", "Pytest"],
        status="In Progress",
        time_spent_minutes=75,
        project="activity-bot",
    )

    stats = tracker.get_statistics()
    assert stats["total_entries"] == 2
    assert stats["completed_entries"] == 1
    assert stats["active_days"] == 2
    assert stats["total_time_minutes"] == 120
    assert stats["total_time_hours"] == 2.0
    assert stats["by_category"] == {"Learning": 1, "Bug Fixing": 1}
    assert stats["by_status"] == {"Completed": 1, "In Progress": 1}
    assert stats["by_technology"]["Python"] == 2
    assert stats["projects"] == ["activity-bot"]


def test_missing_json_file_handled_gracefully(tmp_path: Path) -> None:
    """Missing storage file returns empty results and is created cleanly on add."""
    log_path = tmp_path / "nested" / "missing_log.json"
    tracker = ProgressTracker(storage_path=log_path)

    assert not log_path.exists()
    assert tracker.get_all_entries() == []
    assert tracker.get_statistics()["total_entries"] == 0

    tracker.add_entry(entry_date="2026-12-27", title="First real entry", category="Coding")
    assert log_path.exists()
    assert len(tracker.get_all_entries()) == 1


def test_corrupted_json_raises_storage_error_without_overwriting(tmp_path: Path) -> None:
    """Corrupted JSON raises StorageError and leaves the file intact for recovery."""
    log_path = tmp_path / "learning_log.json"
    corrupted = "{not valid json!!!"
    log_path.write_text(corrupted, encoding="utf-8")

    tracker = ProgressTracker(storage_path=log_path)
    with pytest.raises(StorageError, match="Corrupted JSON"):
        tracker.get_all_entries()

    # Original file content must remain untouched.
    assert log_path.read_text(encoding="utf-8") == corrupted


def test_atomic_write_leaves_no_temp_files_and_preserves_existing_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Atomic writes clean up temp files and keep original data if os.replace fails."""
    tracker = _make_tracker(tmp_path)
    original = tracker.add_entry(
        entry_date="2026-12-27",
        title="Original entry",
        category="Documentation",
    )

    # Normal write leaves no .tmp files behind.
    assert list(tmp_path.glob("*.tmp")) == []

    def fail_replace(src: object, dst: object) -> None:
        raise OSError("Simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(StorageError, match="Simulated replace failure"):
        tracker.add_entry(
            entry_date="2026-12-27",
            title="New entry that fails",
            category="Coding",
        )

    # Temp file cleaned up and original record preserved.
    assert list(tmp_path.glob("*.tmp")) == []
    monkeypatch.undo()
    entries = tracker.get_all_entries()
    assert len(entries) == 1
    assert entries[0]["id"] == original["id"]


def test_cli_add_list_stats_show(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI commands work end-to-end against an isolated JSON file."""
    log_file = tmp_path / "cli_log.json"

    rc_add = main(
        [
            "--file",
            str(log_file),
            "add",
            "--date",
            "2026-12-27",
            "--title",
            "CLI verification task",
            "--description",
            "Testing non-interactive add.",
            "--category",
            "Testing",
            "--technologies",
            "Python, Pytest",
            "--status",
            "Completed",
            "--time-spent",
            "25",
            "--project",
            "github-activity-automation",
        ]
    )
    assert rc_add == 0
    out_add = capsys.readouterr().out
    assert "Entry saved successfully" in out_add

    tracker = ProgressTracker(storage_path=log_file)
    entry_id = tracker.get_all_entries()[0]["id"]

    assert main(["--file", str(log_file), "list"]) == 0
    assert "CLI verification task" in capsys.readouterr().out

    assert main(["--file", str(log_file), "stats"]) == 0
    assert "Total entries:     1" in capsys.readouterr().out

    assert main(["--file", str(log_file), "show", entry_id]) == 0
    assert "Testing non-interactive add." in capsys.readouterr().out

    assert main(["--file", str(log_file), "show", "act-missing"]) == 1
    assert "Entry not found" in capsys.readouterr().err
