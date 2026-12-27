"""Weekly Summary Generator for genuine learning and development activity.

Aggregates activity records from :class:`ProgressTracker` over a Monday-to-Sunday
week (or an explicit validated custom date range), computes factual statistics,
formats a structured Markdown report, and writes it atomically to
``reports/weekly/YYYY-MM-DD_to_YYYY-MM-DD.md`` with overwrite protection.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from automation.daily_report import _escape_table_cell, _format_duration
from automation.progress_tracker import (
    ProgressTracker,
    ProgressTrackerError,
    StorageError,
    ValidationError,
    _normalize_date,
)
from config import LEARNING_LOG_PATH, WEEKLY_REPORTS_DIR, ConfigError, configure_logging, load_config

logger = logging.getLogger("github_activity_automation.weekly_summary")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class WeeklySummaryError(Exception):
    """Base exception for weekly summary generation errors."""


class SummaryExistsError(WeeklySummaryError, FileExistsError):
    """Raised when saving a weekly summary would overwrite an existing file."""


class SummaryWriteError(WeeklySummaryError, OSError):
    """Raised when creating directories or writing a weekly summary file fails."""


# ---------------------------------------------------------------------------
# Date Helpers
# ---------------------------------------------------------------------------


def _default_today_date(tz: ZoneInfo | None = None) -> date:
    """Return today's date in the given timezone (or configured timezone)."""
    if tz is None:
        settings = load_config()
        tz = settings.tzinfo
    return datetime.now(tz).date()


def _monday_of_week(target: date) -> date:
    """Return the Monday belonging to ``target``'s ISO week."""
    return target - timedelta(days=target.weekday())


def _iter_dates(start: date, end: date) -> list[date]:
    """Return every calendar date inclusively from ``start`` through ``end``."""
    span = (end - start).days
    return [start + timedelta(days=offset) for offset in range(span + 1)]


def _format_activity_section(activities: list[dict[str, Any]], empty_message: str) -> list[str]:
    """Format a list of activities for a status-specific Markdown section."""
    if not activities:
        return [empty_message]

    lines: list[str] = []
    for entry in activities:
        entry_date = str(entry.get("date", "Unknown date"))
        title = str(entry.get("title", "Untitled"))
        category = str(entry.get("category", "Uncategorized"))
        minutes = int(entry.get("time_spent_minutes", 0))
        project = entry.get("project")
        description = str(entry.get("description", "")).strip()

        meta_parts = [entry_date, category, f"{minutes} min"]
        if project:
            meta_parts.append(f"Project: {project}")

        lines.append(f"- **{title}** ({' | '.join(meta_parts)})")
        if description:
            lines.append(f"  - {description}")
    return lines


# ---------------------------------------------------------------------------
# WeeklySummaryGenerator
# ---------------------------------------------------------------------------


class WeeklySummaryGenerator:
    """Generates honest, Markdown-formatted weekly progress summaries.

    Args:
        tracker: :class:`ProgressTracker` instance providing genuine activity data.
        reports_dir: Directory where ``YYYY-MM-DD_to_YYYY-MM-DD.md`` reports are saved.
        tzinfo: Optional timezone used to determine the default current week.
    """

    def __init__(
        self,
        tracker: ProgressTracker | None = None,
        reports_dir: Path | str = WEEKLY_REPORTS_DIR,
        tzinfo: ZoneInfo | None = None,
    ) -> None:
        self.tracker = tracker if tracker is not None else ProgressTracker(LEARNING_LOG_PATH)
        self.reports_dir = Path(reports_dir)
        self.tzinfo = tzinfo

    def _resolve_date_range(
        self,
        week_start: str | date | None = None,
        *,
        end_date: str | date | None = None,
    ) -> tuple[str, str]:
        """Resolve and validate ``(start_date_iso, end_date_iso)``.

        - When both ``week_start`` and ``end_date`` are omitted: returns the
          current Monday-to-Sunday week in the configured timezone.
        - When only ``week_start`` is provided: aligns to the Monday-to-Sunday
          week containing ``week_start``.
        - When both ``week_start`` and ``end_date`` are provided: validates and
          uses that exact custom date range.
        - Passing ``end_date`` without ``week_start`` raises :class:`ValidationError`.
        """
        if week_start is None and end_date is not None:
            raise ValidationError("end_date cannot be provided without week_start.")

        if week_start is None and end_date is None:
            today = _default_today_date(self.tzinfo)
            start = _monday_of_week(today)
            end = start + timedelta(days=6)
            return start.isoformat(), end.isoformat()

        start_iso = _normalize_date(week_start)
        start_obj = date.fromisoformat(start_iso)

        if end_date is None:
            monday = _monday_of_week(start_obj)
            sunday = monday + timedelta(days=6)
            return monday.isoformat(), sunday.isoformat()

        end_iso = _normalize_date(end_date)
        if start_iso > end_iso:
            raise ValidationError(
                f"start_date ({start_iso}) cannot be after end_date ({end_iso})."
            )
        return start_iso, end_iso

    def get_summary_path(self, start_date: str | date, end_date: str | date) -> Path:
        """Return ``reports/weekly/YYYY-MM-DD_to_YYYY-MM-DD.md`` for a date range."""
        start_iso = _normalize_date(start_date)
        end_iso = _normalize_date(end_date)
        if start_iso > end_iso:
            raise ValidationError(
                f"start_date ({start_iso}) cannot be after end_date ({end_iso})."
            )
        return self.reports_dir / f"{start_iso}_to_{end_iso}.md"

    def get_weekly_activities(
        self,
        week_start: str | date | None = None,
        *,
        end_date: str | date | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve genuine activity records falling inside the selected range."""
        start_iso, end_iso = self._resolve_date_range(week_start, end_date=end_date)
        return self.tracker.get_entries_by_date_range(start_iso, end_iso)

    def get_daily_breakdown(
        self,
        activities: list[dict[str, Any]],
        start_date: str | date,
        end_date: str | date,
    ) -> list[dict[str, Any]]:
        """Build a day-by-day summary including days with zero recorded activities."""
        start_iso = _normalize_date(start_date)
        end_iso = _normalize_date(end_date)
        if start_iso > end_iso:
            raise ValidationError(
                f"start_date ({start_iso}) cannot be after end_date ({end_iso})."
            )

        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in activities:
            entry_date = str(entry.get("date", ""))
            if entry_date:
                grouped.setdefault(entry_date, []).append(entry)

        breakdown: list[dict[str, Any]] = []
        for current in _iter_dates(date.fromisoformat(start_iso), date.fromisoformat(end_iso)):
            iso = current.isoformat()
            day_entries = grouped.get(iso, [])
            completed = sum(1 for item in day_entries if item.get("status") == "Completed")
            total_minutes = sum(int(item.get("time_spent_minutes", 0)) for item in day_entries)
            breakdown.append(
                {
                    "date": iso,
                    "day_name": current.strftime("%A"),
                    "total_activities": len(day_entries),
                    "completed_count": completed,
                    "time_spent_minutes": total_minutes,
                }
            )
        return breakdown

    def calculate_weekly_statistics(
        self,
        activities: list[dict[str, Any]],
        start_date: str | date | None = None,
        end_date: str | date | None = None,
    ) -> dict[str, Any]:
        """Compute factual weekly statistics strictly from recorded activities."""
        total = len(activities)
        status_counts: Counter[str] = Counter()
        category_counts: Counter[str] = Counter()
        tech_counts: Counter[str] = Counter()
        tech_display: dict[str, str] = {}
        projects: set[str] = set()
        active_dates: set[str] = set()
        total_minutes = 0

        for entry in activities:
            status = str(entry.get("status", "Unknown"))
            category = str(entry.get("category", "Uncategorized"))
            status_counts[status] += 1
            category_counts[category] += 1
            total_minutes += int(entry.get("time_spent_minutes", 0))

            entry_date = entry.get("date")
            if entry_date:
                active_dates.add(str(entry_date))

            project = entry.get("project")
            if project:
                projects.add(str(project).strip())

            for tech in entry.get("technologies", []):
                cleaned = str(tech).strip()
                if cleaned:
                    key = cleaned.lower()
                    tech_display.setdefault(key, cleaned)
                    tech_counts[key] += 1

        completed = status_counts.get("Completed", 0)
        in_progress = status_counts.get("In Progress", 0)
        planned = status_counts.get("Planned", 0)
        completion_rate = round((completed / total) * 100, 1) if total > 0 else 0.0

        technologies_sorted = [
            (tech_display[key], count)
            for key, count in sorted(
                tech_counts.items(),
                key=lambda item: (-item[1], tech_display[item[0]].lower()),
            )
        ]

        categories_sorted = dict(
            sorted(
                category_counts.items(),
                key=lambda item: (-item[1], item[0].lower()),
            )
        )

        stats: dict[str, Any] = {
            "total_activities": total,
            "completed_count": completed,
            "in_progress_count": in_progress,
            "planned_count": planned,
            "total_time_minutes": total_minutes,
            "total_time_hours": round(total_minutes / 60, 2),
            "completion_rate": completion_rate,
            "active_days": len(active_dates),
            "categories": categories_sorted,
            "technologies": technologies_sorted,
            "projects": sorted(projects, key=str.lower),
        }

        if start_date is not None and end_date is not None:
            breakdown = self.get_daily_breakdown(activities, start_date, end_date)
            stats["daily_counts"] = {
                day["date"]: day["total_activities"] for day in breakdown
            }
            stats["total_days_in_range"] = len(breakdown)
        return stats

    def format_markdown(
        self,
        start_date: str | date,
        end_date: str | date,
        activities: list[dict[str, Any]],
        statistics: dict[str, Any] | None = None,
        daily_breakdown: list[dict[str, Any]] | None = None,
    ) -> str:
        """Render a structured, honest Markdown weekly progress report."""
        start_iso = _normalize_date(start_date)
        end_iso = _normalize_date(end_date)
        if start_iso > end_iso:
            raise ValidationError(
                f"start_date ({start_iso}) cannot be after end_date ({end_iso})."
            )

        breakdown = (
            daily_breakdown
            if daily_breakdown is not None
            else self.get_daily_breakdown(activities, start_iso, end_iso)
        )
        stats = (
            statistics
            if statistics is not None
            else self.calculate_weekly_statistics(activities, start_iso, end_iso)
        )

        completed_items = [item for item in activities if item.get("status") == "Completed"]
        in_progress_items = [item for item in activities if item.get("status") == "In Progress"]
        planned_items = [item for item in activities if item.get("status") == "Planned"]

        time_display = _format_duration(stats["total_time_minutes"])

        lines: list[str] = [
            "# Weekly Progress Report",
            "",
            f"**Week:** {start_iso} to {end_iso}",
            "",
            "## 1. Weekly Overview",
            f"- Total activities: {stats['total_activities']}",
            f"- Completed activities: {stats['completed_count']}",
            f"- In-progress activities: {stats['in_progress_count']}",
            f"- Planned activities: {stats['planned_count']}",
            f"- Total time spent: {time_display}",
            f"- Active days: {stats['active_days']} of {len(breakdown)}",
            f"- Completion rate: {stats['completion_rate']}%",
            "",
            "## 2. Daily Activity Breakdown",
            "",
            "| Day | Activities | Completed | Time Spent |",
            "|-----|------------|-----------|------------|",
        ]

        for day in breakdown:
            day_label = _escape_table_cell(f"{day['day_name']} ({day['date']})")
            lines.append(
                f"| {day_label} | {day['total_activities']} | "
                f"{day['completed_count']} | {day['time_spent_minutes']} min |"
            )

        lines.extend(["", "## 3. Activities Completed", ""])
        lines.extend(_format_activity_section(completed_items, "No completed activities recorded."))

        lines.extend(["", "## 4. Work In Progress", ""])
        lines.extend(
            _format_activity_section(in_progress_items, "No in-progress activities recorded.")
        )

        lines.extend(["", "## 5. Planned Activities", ""])
        lines.extend(_format_activity_section(planned_items, "No planned activities recorded."))

        lines.extend(["", "## 6. Categories Covered", ""])
        if stats["categories"]:
            for category, count in stats["categories"].items():
                label = "activity" if count == 1 else "activities"
                lines.append(f"- {category}: {count} {label}")
        else:
            lines.append("- None recorded")

        lines.extend(["", "## 7. Technologies Used", ""])
        if stats["technologies"]:
            for tech_name, count in stats["technologies"]:
                label = "activity" if count == 1 else "activities"
                lines.append(f"- {tech_name} ({count} {label})")
        else:
            lines.append("- None recorded")

        lines.extend(["", "## 8. Projects Worked On", ""])
        if stats["projects"]:
            for project in stats["projects"]:
                lines.append(f"- {project}")
        else:
            lines.append("- None recorded")

        lines.extend(["", "## 9. Weekly Summary", ""])
        if not activities:
            lines.append(
                f"No genuine activities were recorded between {start_iso} and {end_iso}. "
                "No accomplishments, commits, metrics, or future objectives have been fabricated."
            )
        else:
            summary_parts = [
                (
                    f"Between {start_iso} and {end_iso}, {stats['total_activities']} "
                    f"{'activity was' if stats['total_activities'] == 1 else 'activities were'} "
                    f"recorded across {stats['active_days']} active "
                    f"{'day' if stats['active_days'] == 1 else 'days'}, totaling {time_display}."
                ),
                (
                    f"{stats['completed_count']} completed "
                    f"({stats['completion_rate']}% completion rate), "
                    f"{stats['in_progress_count']} in progress, "
                    f"and {stats['planned_count']} planned."
                ),
            ]
            if stats["categories"]:
                top_categories = ", ".join(stats["categories"].keys())
                summary_parts.append(f"Recorded categories: {top_categories}.")
            if stats["projects"]:
                summary_parts.append(f"Recorded projects: {', '.join(stats['projects'])}.")
            lines.append(" ".join(summary_parts))

        return "\n".join(lines) + "\n"

    def preview_summary(
        self,
        week_start: str | date | None = None,
        *,
        end_date: str | date | None = None,
    ) -> str:
        """Build and return the Markdown weekly summary without writing to disk."""
        start_iso, end_iso = self._resolve_date_range(week_start, end_date=end_date)
        activities = self.get_weekly_activities(start_iso, end_date=end_iso)
        breakdown = self.get_daily_breakdown(activities, start_iso, end_iso)
        stats = self.calculate_weekly_statistics(activities, start_iso, end_iso)
        return self.format_markdown(start_iso, end_iso, activities, stats, breakdown)

    def save_summary(
        self,
        start_date: str | date,
        end_date: str | date,
        content: str,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Write Markdown summary atomically to ``reports/weekly/YYYY-MM-DD_to_YYYY-MM-DD.md``.

        Raises:
            SummaryExistsError: If the target file exists and ``overwrite`` is False.
            SummaryWriteError: If directory creation or atomic file writing fails.
        """
        summary_path = self.get_summary_path(start_date, end_date)
        if summary_path.exists() and not overwrite:
            raise SummaryExistsError(
                f"Weekly summary already exists at {summary_path}. "
                "Use overwrite=True or --overwrite to replace it."
            )

        temp_path: Path | None = None
        try:
            self.reports_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.reports_dir,
                prefix=f".{summary_path.stem}_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                temp_path = Path(tmp_file.name)
                tmp_file.write(content)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(temp_path, summary_path)
            temp_path = None
        except PermissionError as exc:
            raise SummaryWriteError(
                f"Permission denied while writing weekly summary {summary_path}: {exc}"
            ) from exc
        except OSError as exc:
            raise SummaryWriteError(
                f"Failed to write weekly summary {summary_path}: {exc}"
            ) from exc
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    logger.warning("Could not remove temporary summary file %s", temp_path)

        logger.info("Saved weekly summary to %s.", summary_path)
        return summary_path

    def generate_summary(
        self,
        week_start: str | date | None = None,
        *,
        end_date: str | date | None = None,
        overwrite: bool = False,
    ) -> Path:
        """Build and save the weekly Markdown summary for the selected week or range."""
        start_iso, end_iso = self._resolve_date_range(week_start, end_date=end_date)
        content = self.preview_summary(start_iso, end_date=end_iso)
        return self.save_summary(start_iso, end_iso, content, overwrite=overwrite)

    def list_summaries(self) -> list[Path]:
        """Return existing weekly Markdown summary paths sorted chronologically."""
        if not self.reports_dir.exists():
            return []
        return sorted(
            path
            for path in self.reports_dir.glob("*.md")
            if path.is_file()
        )


# ---------------------------------------------------------------------------
# CLI Interface
# ---------------------------------------------------------------------------


def _add_range_args(subparser: argparse.ArgumentParser) -> None:
    """Attach week/custom date-range flags to a subcommand parser."""
    subparser.add_argument(
        "--week-start",
        help="Any date (typically Monday) in YYYY-MM-DD format for a Monday-Sunday week.",
    )
    subparser.add_argument(
        "--start-date",
        help="Custom range start date in YYYY-MM-DD format (use with --end-date).",
    )
    subparser.add_argument(
        "--end-date",
        help="Custom range end date in YYYY-MM-DD format (use with --start-date).",
    )


def _extract_range_args(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """Validate mutually exclusive CLI date-range arguments."""
    if args.week_start and (args.start_date or args.end_date):
        raise ValidationError(
            "Do not combine --week-start with --start-date or --end-date."
        )
    if args.start_date or args.end_date:
        if not (args.start_date and args.end_date):
            raise ValidationError(
                "--start-date and --end-date must be provided together."
            )
        return args.start_date, args.end_date
    return args.week_start, None


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for weekly summaries."""
    parser = argparse.ArgumentParser(
        prog="python -m automation.weekly_summary",
        description="Generate honest weekly Markdown summaries from learning_log.json.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=LEARNING_LOG_PATH,
        help="Optional path to learning_log.json.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=WEEKLY_REPORTS_DIR,
        help="Optional directory for weekly summary output.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    gen_parser = subparsers.add_parser("generate", help="Generate and save a weekly summary.")
    _add_range_args(gen_parser)
    gen_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing an existing summary for the selected week.",
    )

    preview_parser = subparsers.add_parser("preview", help="Print a summary without saving.")
    _add_range_args(preview_parser)

    subparsers.add_parser("list", help="List saved weekly progress reports.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for weekly summary generation."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        settings = load_config()
        configure_logging(
            level=settings.log_level,
            log_file=None,
            secret_values=(settings.github_token,) if settings.github_token else (),
        )
        tzinfo = settings.tzinfo
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    tracker = ProgressTracker(storage_path=args.log_file)
    generator = WeeklySummaryGenerator(
        tracker=tracker,
        reports_dir=args.output_dir,
        tzinfo=tzinfo,
    )

    try:
        if args.command == "generate":
            start_arg, end_arg = _extract_range_args(args)
            summary_path = generator.generate_summary(
                week_start=start_arg,
                end_date=end_arg,
                overwrite=args.overwrite,
            )
            print(f"Weekly summary saved: {summary_path}")
            return 0

        if args.command == "preview":
            start_arg, end_arg = _extract_range_args(args)
            markdown = generator.preview_summary(week_start=start_arg, end_date=end_arg)
            print(markdown, end="")
            return 0

        if args.command == "list":
            summaries = generator.list_summaries()
            if not summaries:
                print("No weekly summaries found.")
                return 0
            print(f"Found {len(summaries)} weekly summar{'y' if len(summaries) == 1 else 'ies'}:")
            for summary in summaries:
                print(f"  - {summary}")
            return 0

        parser.error(f"Unknown command: {args.command}")
    except (ValidationError, StorageError, ProgressTrackerError, WeeklySummaryError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
