"""Automatic Daily Progress Report Generator.

Reads genuine recorded activities from :class:`ProgressTracker`, computes
factual daily statistics, formats clean Markdown reports, and writes them
atomically to ``reports/daily/YYYY-MM-DD.md`` without overwriting existing
reports unless explicitly requested.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from automation.progress_tracker import (
    ProgressTracker,
    ProgressTrackerError,
    StorageError,
    ValidationError,
    _normalize_date,
)
from config import DAILY_REPORTS_DIR, LEARNING_LOG_PATH, ConfigError, configure_logging, load_config

logger = logging.getLogger("github_activity_automation.daily_report")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class DailyReportError(Exception):
    """Base exception for daily report generation errors."""


class ReportExistsError(DailyReportError, FileExistsError):
    """Raised when saving a report would overwrite an existing file."""


class ReportWriteError(DailyReportError, OSError):
    """Raised when creating directories or writing a report file fails."""


# ---------------------------------------------------------------------------
# Markdown Formatting Helpers
# ---------------------------------------------------------------------------


def _escape_table_cell(value: str) -> str:
    """Escape pipe characters and collapse newlines for safe Markdown table cells."""
    return value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", r"\|").strip()


def _format_duration(minutes: int) -> str:
    """Format duration in minutes into a concise, readable string."""
    if minutes < 60:
        return f"{minutes} min"
    hours, rem = divmod(minutes, 60)
    if rem == 0:
        return f"{minutes} min ({hours} hr)" if hours == 1 else f"{minutes} min ({hours} hrs)"
    return f"{minutes} min ({hours}h {rem}m)"


def _default_today(tz: ZoneInfo | None = None) -> str:
    """Return today's ISO date string using the given timezone (or configured timezone)."""
    if tz is None:
        settings = load_config()
        tz = settings.tzinfo
    return datetime.now(tz).date().isoformat()


# ---------------------------------------------------------------------------
# DailyReportGenerator
# ---------------------------------------------------------------------------


class DailyReportGenerator:
    """Generates honest, Markdown-formatted daily progress reports.

    Args:
        tracker: :class:`ProgressTracker` instance providing genuine activity data.
        reports_dir: Directory where ``YYYY-MM-DD.md`` reports are stored.
        tzinfo: Optional timezone used when ``report_date`` is omitted.
    """

    def __init__(
        self,
        tracker: ProgressTracker | None = None,
        reports_dir: Path | str = DAILY_REPORTS_DIR,
        tzinfo: ZoneInfo | None = None,
    ) -> None:
        self.tracker = tracker if tracker is not None else ProgressTracker(LEARNING_LOG_PATH)
        self.reports_dir = Path(reports_dir)
        self.tzinfo = tzinfo

    def _resolve_date(self, report_date: str | date | None) -> str:
        """Normalize an explicit date or resolve today's date in configured timezone."""
        if report_date is None:
            return _default_today(self.tzinfo)
        return _normalize_date(report_date)

    def get_report_path(self, report_date: str | date) -> Path:
        """Return the output file path ``reports/daily/YYYY-MM-DD.md`` for ``report_date``."""
        normalized_date = _normalize_date(report_date)
        return self.reports_dir / f"{normalized_date}.md"

    def get_daily_activities(self, report_date: str | date | None = None) -> list[dict[str, Any]]:
        """Retrieve genuine activity records for the given date."""
        resolved_date = self._resolve_date(report_date)
        return self.tracker.get_entries_by_date(resolved_date)

    def calculate_daily_statistics(
        self,
        activities: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute factual summary statistics from a list of daily activities."""
        total = len(activities)
        status_counts: Counter[str] = Counter()
        category_counts: Counter[str] = Counter()
        tech_counts: Counter[str] = Counter()
        tech_display: dict[str, str] = {}
        projects: set[str] = set()
        total_minutes = 0

        for entry in activities:
            status = str(entry.get("status", "Unknown"))
            category = str(entry.get("category", "Uncategorized"))
            status_counts[status] += 1
            category_counts[category] += 1
            total_minutes += int(entry.get("time_spent_minutes", 0))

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

        return {
            "total_activities": total,
            "completed_count": completed,
            "in_progress_count": in_progress,
            "planned_count": planned,
            "total_time_minutes": total_minutes,
            "total_time_hours": round(total_minutes / 60, 2),
            "completion_rate": completion_rate,
            "categories": dict(category_counts.most_common()),
            "technologies": technologies_sorted,
            "projects": sorted(projects, key=str.lower),
        }

    def format_markdown(
        self,
        report_date: str | date,
        activities: list[dict[str, Any]],
        statistics: dict[str, Any] | None = None,
    ) -> str:
        """Render a professional, honest Markdown daily progress report."""
        normalized_date = _normalize_date(report_date)
        stats = (
            statistics
            if statistics is not None
            else self.calculate_daily_statistics(activities)
        )

        lines: list[str] = [
            "# Daily Progress Report",
            "",
            f"Date: {normalized_date}",
            "",
            "## Overview",
            f"- Total activities: {stats['total_activities']}",
            f"- Completed tasks: {stats['completed_count']}",
            f"- In-progress tasks: {stats['in_progress_count']}",
            f"- Planned tasks: {stats['planned_count']}",
            f"- Total time spent: {_format_duration(stats['total_time_minutes'])}",
            f"- Categories covered: {len(stats['categories'])}",
            "",
        ]

        if not activities:
            lines.extend(
                [
                    "## Activities",
                    "No activities were recorded for this date.",
                    "",
                    "## Activity Details",
                    "No activity details available.",
                    "",
                    "## Categories Covered",
                    "- None recorded",
                    "",
                    "## Technologies Used",
                    "- None recorded",
                    "",
                    "## Projects Worked On",
                    "- None recorded",
                    "",
                    "## Daily Summary",
                    f"No genuine activities were recorded on {normalized_date}. "
                    "No accomplishments, metrics, or next objectives have been fabricated.",
                ]
            )
            return "\n".join(lines) + "\n"

        # Activities summary table
        lines.extend(
            [
                "## Activities",
                "| Task | Category | Status | Time |",
                "|------|----------|--------|------|",
            ]
        )
        for entry in activities:
            title = _escape_table_cell(str(entry.get("title", "")))
            category = _escape_table_cell(str(entry.get("category", "")))
            status = _escape_table_cell(str(entry.get("status", "")))
            minutes = int(entry.get("time_spent_minutes", 0))
            lines.append(f"| {title} | {category} | {status} | {minutes} min |")

        # Activity-wise descriptions
        lines.extend(["", "## Activity Details"])
        for entry in activities:
            title = str(entry.get("title", "Untitled"))
            category = str(entry.get("category", "Uncategorized"))
            status = str(entry.get("status", "Unknown"))
            minutes = int(entry.get("time_spent_minutes", 0))
            project = entry.get("project")
            techs = entry.get("technologies") or []
            description = str(entry.get("description", "")).strip()

            lines.append(f"### {title}")
            meta_parts = [f"Category: {category}", f"Status: {status}", f"Time: {minutes} min"]
            if project:
                meta_parts.append(f"Project: {project}")
            if techs:
                meta_parts.append(f"Technologies: {', '.join(str(t) for t in techs)}")
            lines.append(f"- {' | '.join(meta_parts)}")
            if description:
                lines.append(f"- Description: {description}")
            else:
                lines.append("- Description: No description provided.")
            lines.append("")

        # Categories covered
        lines.append("## Categories Covered")
        for category, count in stats["categories"].items():
            label = "activity" if count == 1 else "activities"
            lines.append(f"- {category}: {count} {label}")

        # Technologies used
        lines.extend(["", "## Technologies Used"])
        if stats["technologies"]:
            for tech_name, count in stats["technologies"]:
                label = "activity" if count == 1 else "activities"
                lines.append(f"- {tech_name} ({count} {label})")
        else:
            lines.append("- None recorded")

        # Projects worked on
        lines.extend(["", "## Projects Worked On"])
        if stats["projects"]:
            for project in stats["projects"]:
                lines.append(f"- {project}")
        else:
            lines.append("- None recorded")

        # Factual daily productivity summary
        summary_sentences = [
            (
                f"Recorded {stats['total_activities']} "
                f"{'activity' if stats['total_activities'] == 1 else 'activities'} "
                f"on {normalized_date} totaling {_format_duration(stats['total_time_minutes'])}."
            ),
            (
                f"{stats['completed_count']} completed "
                f"({stats['completion_rate']}% completion rate), "
                f"{stats['in_progress_count']} in progress, "
                f"and {stats['planned_count']} planned."
            ),
        ]
        if stats["categories"]:
            categories_list = ", ".join(stats["categories"].keys())
            summary_sentences.append(f"Work spanned: {categories_list}.")

        lines.extend(["", "## Daily Summary", " ".join(summary_sentences)])
        return "\n".join(lines) + "\n"

    def preview_report(self, report_date: str | date | None = None) -> str:
        """Generate and return the Markdown report string without writing to disk."""
        resolved_date = self._resolve_date(report_date)
        activities = self.get_daily_activities(resolved_date)
        stats = self.calculate_daily_statistics(activities)
        return self.format_markdown(resolved_date, activities, stats)

    def save_report(
        self,
        report_date: str | date,
        content: str,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Save Markdown report content atomically to ``reports/daily/YYYY-MM-DD.md``.

        Raises:
            ReportExistsError: If the target file already exists and ``overwrite`` is False.
            ReportWriteError: If directory creation or atomic file writing fails.
        """
        report_path = self.get_report_path(report_date)
        if report_path.exists() and not overwrite:
            raise ReportExistsError(
                f"Report already exists at {report_path}. "
                "Use overwrite=True or --overwrite to replace it."
            )

        temp_path: Path | None = None
        try:
            self.reports_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.reports_dir,
                prefix=f".{report_path.stem}_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                temp_path = Path(tmp_file.name)
                tmp_file.write(content)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(temp_path, report_path)
            temp_path = None
        except PermissionError as exc:
            raise ReportWriteError(
                f"Permission denied while writing report {report_path}: {exc}"
            ) from exc
        except OSError as exc:
            raise ReportWriteError(
                f"Failed to write report {report_path}: {exc}"
            ) from exc
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    logger.warning("Could not remove temporary report file %s", temp_path)

        logger.info("Saved daily report to %s.", report_path)
        return report_path

    def generate_report(
        self,
        report_date: str | date | None = None,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Build and save the daily Markdown report for ``report_date``."""
        resolved_date = self._resolve_date(report_date)
        content = self.preview_report(resolved_date)
        return self.save_report(resolved_date, content, overwrite=overwrite)

    def list_reports(self) -> list[Path]:
        """Return existing daily Markdown report paths sorted chronologically."""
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


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for daily reports."""
    parser = argparse.ArgumentParser(
        prog="python -m automation.daily_report",
        description="Generate honest daily Markdown progress reports from learning_log.json.",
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
        default=DAILY_REPORTS_DIR,
        help="Optional directory for daily report output.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    gen_parser = subparsers.add_parser("generate", help="Generate and save a daily report.")
    gen_parser.add_argument("--date", help="Target date in YYYY-MM-DD format.")
    gen_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow replacing an existing report for the target date.",
    )

    preview_parser = subparsers.add_parser("preview", help="Print a report without saving.")
    preview_parser.add_argument("--date", help="Target date in YYYY-MM-DD format.")

    subparsers.add_parser("list", help="List saved daily progress reports.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for daily report generation."""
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
    generator = DailyReportGenerator(
        tracker=tracker,
        reports_dir=args.output_dir,
        tzinfo=tzinfo,
    )

    try:
        if args.command == "generate":
            report_path = generator.generate_report(
                report_date=args.date,
                overwrite=args.overwrite,
            )
            print(f"Daily report saved: {report_path}")
            return 0

        if args.command == "preview":
            markdown = generator.preview_report(report_date=args.date)
            print(markdown, end="")
            return 0

        if args.command == "list":
            reports = generator.list_reports()
            if not reports:
                print("No daily reports found.")
                return 0
            print(f"Found {len(reports)} daily report{'s' if len(reports) != 1 else ''}:")
            for report in reports:
                print(f"  - {report}")
            return 0

        parser.error(f"Unknown command: {args.command}")
    except (ValidationError, StorageError, ProgressTrackerError, DailyReportError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
