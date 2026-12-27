"""Genuine learning and development progress tracker backed by atomic JSON storage.

Provides the :class:`ProgressTracker` class for validated CRUD operations,
duplicate prevention, date-range filtering, and summary statistics, plus a CLI
for interactive or scripted local tracking on Windows and CI environments.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Final

from config import LEARNING_LOG_PATH, ConfigError, configure_logging, load_config

logger = logging.getLogger("github_activity_automation.progress_tracker")

# ---------------------------------------------------------------------------
# Schema & Validation Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: Final[str] = "1.0"

ALLOWED_CATEGORIES: Final[tuple[str, ...]] = (
    "Coding",
    "Learning",
    "Project Development",
    "Bug Fixing",
    "Documentation",
    "Testing",
    "Research",
)
_CATEGORY_LOOKUP: Final[dict[str, str]] = {
    category.lower(): category for category in ALLOWED_CATEGORIES
}

ALLOWED_STATUSES: Final[tuple[str, ...]] = (
    "Planned",
    "In Progress",
    "Completed",
)
_STATUS_LOOKUP: Final[dict[str, str]] = {
    status.lower(): status for status in ALLOWED_STATUSES
}

_ISO_DATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WHITESPACE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s+")
_UPDATABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "date",
        "title",
        "description",
        "category",
        "technologies",
        "status",
        "time_spent_minutes",
        "project",
    }
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ProgressTrackerError(Exception):
    """Base exception for progress tracker errors."""


class ValidationError(ProgressTrackerError, ValueError):
    """Raised when an activity entry fails validation rules."""


class DuplicateEntryError(ProgressTrackerError):
    """Raised when attempting to add or update an entry to match an existing one."""


class EntryNotFoundError(ProgressTrackerError, KeyError):
    """Raised when a requested activity entry ID does not exist."""


class StorageError(ProgressTrackerError):
    """Raised when reading or writing the JSON storage file fails."""


# ---------------------------------------------------------------------------
# Normalization & Validation Helpers
# ---------------------------------------------------------------------------


def _collapse_spaces(value: str) -> str:
    """Trim surrounding whitespace and collapse internal runs of spaces."""
    return _WHITESPACE_PATTERN.sub(" ", value.strip())


def _normalize_date(value: Any) -> str:
    """Validate and return an ISO 8601 date string (``YYYY-MM-DD``)."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise ValidationError(
            f"Invalid date type: {type(value).__name__}. Expected YYYY-MM-DD string."
        )
    cleaned = value.strip()
    if not _ISO_DATE_PATTERN.fullmatch(cleaned):
        raise ValidationError(
            f"Invalid date format: {value!r}. Expected YYYY-MM-DD."
        )
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValidationError(
            f"Invalid calendar date: {value!r}. Expected YYYY-MM-DD."
        ) from exc
    return parsed.isoformat()


def _normalize_title(value: Any) -> str:
    """Validate and normalize a non-empty task title."""
    if not isinstance(value, str):
        raise ValidationError("Task title must be a non-empty string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValidationError("Task title cannot be empty.")
    return cleaned


def _normalize_description(value: Any) -> str:
    """Validate and normalize an activity description string."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError("Description must be a string.")
    return value.strip()


def _normalize_category(value: Any) -> str:
    """Validate and canonicalize an activity category."""
    if not isinstance(value, str):
        raise ValidationError(
            f"Category must be a string. Allowed: {', '.join(ALLOWED_CATEGORIES)}."
        )
    key = _collapse_spaces(value).lower()
    canonical = _CATEGORY_LOOKUP.get(key)
    if canonical is None:
        raise ValidationError(
            f"Invalid category: {value!r}. Allowed: {', '.join(ALLOWED_CATEGORIES)}."
        )
    return canonical


def _normalize_status(value: Any) -> str:
    """Validate and canonicalize an activity completion status."""
    if not isinstance(value, str):
        raise ValidationError(
            f"Status must be a string. Allowed: {', '.join(ALLOWED_STATUSES)}."
        )
    key = _collapse_spaces(value).lower()
    canonical = _STATUS_LOOKUP.get(key)
    if canonical is None:
        raise ValidationError(
            f"Invalid status: {value!r}. Allowed: {', '.join(ALLOWED_STATUSES)}."
        )
    return canonical


def _normalize_technologies(value: Any) -> list[str]:
    """Validate and deduplicate a sequence of technology names.

    Rejects plain strings, non-list/tuple/set values, empty strings, and
    non-string items. Preserves first-seen order while deduplicating
    case-insensitively.
    """
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set)):
        raise ValidationError(
            "Technologies must be a list of non-empty strings."
        )

    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValidationError(
                f"Invalid technology value: {item!r}. Each item must be a non-empty string."
            )
        cleaned = item.strip()
        if not cleaned:
            raise ValidationError("Technology values cannot be empty or whitespace.")
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(cleaned)
    return normalized


def _normalize_time_spent(value: Any) -> int:
    """Validate non-negative integer minutes spent on an activity."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"Invalid time_spent_minutes: {value!r}. Expected a non-negative integer."
        )
    if value < 0:
        raise ValidationError(
            f"time_spent_minutes cannot be negative: {value}."
        )
    return value


def _normalize_project(value: Any) -> str | None:
    """Validate optional project name, normalizing blank strings to ``None``."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("Project name must be a string or None.")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _entry_fingerprint(entry: dict[str, Any]) -> tuple[str, str, str, str]:
    """Compute a duplicate-detection key for an entry.

    Two activities are considered duplicates only when they share the same
    date, normalized title, category, and project name. Sharing only a date
    or technology is explicitly allowed.
    """
    title_key = _collapse_spaces(entry["title"]).lower()
    category_key = entry["category"].lower()
    project_key = _collapse_spaces(entry["project"]).lower() if entry.get("project") else ""
    return (entry["date"], title_key, category_key, project_key)


def _utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# ProgressTracker
# ---------------------------------------------------------------------------


class ProgressTracker:
    """Manages validated, deduplicated progress entries in a JSON file.

    Args:
        storage_path: Path to the JSON learning log file. Defaults to
            ``data/learning_log.json`` from :mod:`config`.
    """

    def __init__(self, storage_path: Path | str = LEARNING_LOG_PATH) -> None:
        self.storage_path = Path(storage_path)

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    @staticmethod
    def validate_entry(entry: dict[str, Any]) -> dict[str, Any]:
        """Validate and return a normalized copy of an activity entry dictionary.

        Required keys:
            ``date``, ``title``, ``category``, ``status``, ``time_spent_minutes``.

        Optional keys:
            ``id``, ``description``, ``technologies``, ``project``,
            ``created_at``, ``updated_at``.

        Raises:
            ValidationError: If any field is missing or invalid.
        """
        if not isinstance(entry, dict):
            raise ValidationError("Entry must be a dictionary.")

        required_fields = (
            "date",
            "title",
            "category",
            "status",
            "time_spent_minutes",
        )
        missing = [field for field in required_fields if field not in entry]
        if missing:
            raise ValidationError(
                f"Missing required entry field(s): {', '.join(missing)}."
            )

        normalized: dict[str, Any] = {
            "date": _normalize_date(entry["date"]),
            "title": _normalize_title(entry["title"]),
            "description": _normalize_description(entry.get("description", "")),
            "category": _normalize_category(entry["category"]),
            "technologies": _normalize_technologies(entry.get("technologies", [])),
            "status": _normalize_status(entry["status"]),
            "time_spent_minutes": _normalize_time_spent(entry["time_spent_minutes"]),
            "project": _normalize_project(entry.get("project")),
        }

        if "id" in entry and entry["id"] is not None:
            if not isinstance(entry["id"], str) or not entry["id"].strip():
                raise ValidationError("Entry ID must be a non-empty string.")
            normalized["id"] = entry["id"].strip()

        for ts_field in ("created_at", "updated_at"):
            if ts_field in entry and entry[ts_field] is not None:
                if not isinstance(entry[ts_field], str) or not entry[ts_field].strip():
                    raise ValidationError(f"{ts_field} must be a non-empty ISO string.")
                normalized[ts_field] = entry[ts_field].strip()

        return normalized

    # ------------------------------------------------------------------
    # Storage Helpers (Safe Read & Atomic Write)
    # ------------------------------------------------------------------

    def _empty_store(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "entries": []}

    def _load_store(self) -> dict[str, Any]:
        """Safely read and validate the JSON storage structure.

        Returns an empty store if the file does not yet exist. Never overwrites
        a corrupted file; raises :class:`StorageError` instead.
        """
        if not self.storage_path.exists():
            logger.warning(
                "Storage file does not exist yet at %s; treating as empty log.",
                self.storage_path,
            )
            return self._empty_store()

        try:
            raw_text = self.storage_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StorageError(
                f"Failed to read storage file {self.storage_path}: {exc}"
            ) from exc

        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise StorageError(
                f"Corrupted JSON in {self.storage_path} (line {exc.lineno}, col {exc.colno}): "
                f"{exc.msg}"
            ) from exc

        if not isinstance(data, dict):
            raise StorageError(
                f"Invalid JSON root in {self.storage_path}: expected an object."
            )
        if data.get("schema_version") != SCHEMA_VERSION:
            raise StorageError(
                f"Unsupported schema_version in {self.storage_path}: "
                f"{data.get('schema_version')!r}. Expected {SCHEMA_VERSION!r}."
            )
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise StorageError(
                f"Invalid 'entries' field in {self.storage_path}: expected a list."
            )
        return data

    def _write_store_atomic(self, store: dict[str, Any]) -> None:
        """Persist the store dictionary atomically using temp file + fsync + replace."""
        parent_dir = self.storage_path.parent
        temp_path: Path | None = None
        try:
            parent_dir.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(store, indent=2, ensure_ascii=False) + "\n"

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent_dir,
                prefix=f".{self.storage_path.stem}_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                temp_path = Path(tmp_file.name)
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(temp_path, self.storage_path)
            temp_path = None
        except OSError as exc:
            raise StorageError(
                f"Failed to write storage file {self.storage_path}: {exc}"
            ) from exc
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    logger.warning("Could not remove temporary file %s", temp_path)

    def _generate_unique_id(self, existing_ids: set[str]) -> str:
        """Generate a unique readable entry ID."""
        while True:
            candidate = f"act-{uuid.uuid4().hex[:12]}"
            if candidate not in existing_ids:
                return candidate

    # ------------------------------------------------------------------
    # CRUD & Query Methods
    # ------------------------------------------------------------------

    def get_all_entries(self) -> list[dict[str, Any]]:
        """Return all stored activity entries sorted chronologically by date."""
        store = self._load_store()
        entries = list(store["entries"])
        entries.sort(key=lambda item: (item.get("date", ""), item.get("created_at", "")))
        return entries

    def get_entry_by_id(self, entry_id: str) -> dict[str, Any] | None:
        """Return the entry matching ``entry_id``, or ``None`` if not found."""
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValidationError("entry_id must be a non-empty string.")
        target = entry_id.strip()
        store = self._load_store()
        for entry in store["entries"]:
            if entry.get("id") == target:
                return dict(entry)
        return None

    def get_entries_by_date(self, target_date: str | date) -> list[dict[str, Any]]:
        """Return all entries recorded on ``target_date`` (``YYYY-MM-DD``)."""
        normalized_date = _normalize_date(target_date)
        return [
            dict(entry)
            for entry in self.get_all_entries()
            if entry.get("date") == normalized_date
        ]

    def get_entries_by_date_range(
        self,
        start_date: str | date,
        end_date: str | date,
    ) -> list[dict[str, Any]]:
        """Return all entries whose date is inclusively between ``start_date`` and ``end_date``."""
        start_iso = _normalize_date(start_date)
        end_iso = _normalize_date(end_date)
        if start_iso > end_iso:
            raise ValidationError(
                f"start_date ({start_iso}) cannot be after end_date ({end_iso})."
            )
        return [
            dict(entry)
            for entry in self.get_all_entries()
            if start_iso <= entry.get("date", "") <= end_iso
        ]

    def add_entry(
        self,
        *,
        entry_date: str | date,
        title: str,
        category: str,
        description: str = "",
        technologies: list[str] | tuple[str, ...] | set[str] | None = None,
        status: str = "Completed",
        time_spent_minutes: int = 0,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Validate, deduplicate, and persist a new genuine activity entry.

        Raises:
            ValidationError: If any field is invalid.
            DuplicateEntryError: If an equivalent entry already exists.
            StorageError: If reading or writing storage fails.
        """
        candidate = self.validate_entry(
            {
                "date": entry_date,
                "title": title,
                "description": description,
                "category": category,
                "technologies": [] if technologies is None else technologies,
                "status": status,
                "time_spent_minutes": time_spent_minutes,
                "project": project,
            }
        )

        store = self._load_store()
        existing_entries: list[dict[str, Any]] = store["entries"]
        candidate_fp = _entry_fingerprint(candidate)

        for existing in existing_entries:
            if _entry_fingerprint(existing) == candidate_fp:
                raise DuplicateEntryError(
                    f"Duplicate entry detected for date={candidate['date']}, "
                    f"title={candidate['title']!r}, category={candidate['category']!r}, "
                    f"project={candidate['project']!r}."
                )

        existing_ids = {str(item.get("id", "")) for item in existing_entries}
        now_iso = _utc_now_iso()
        new_entry: dict[str, Any] = {
            "id": self._generate_unique_id(existing_ids),
            **candidate,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

        existing_entries.append(new_entry)
        self._write_store_atomic(store)
        logger.info("Added activity entry %s (%s).", new_entry["id"], new_entry["date"])
        return dict(new_entry)

    def update_entry(self, entry_id: str, **updates: Any) -> dict[str, Any]:
        """Update one or more fields on an existing entry and persist atomically.

        Raises:
            ValidationError: If ``entry_id``, field names, or updated values are invalid.
            EntryNotFoundError: If no entry matches ``entry_id``.
            DuplicateEntryError: If the updated entry duplicates another record.
            StorageError: If reading or writing storage fails.
        """
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValidationError("entry_id must be a non-empty string.")
        if not updates:
            raise ValidationError("At least one field must be provided to update.")

        invalid_fields = sorted(set(updates.keys()) - _UPDATABLE_FIELDS)
        if invalid_fields:
            raise ValidationError(
                f"Cannot update field(s): {', '.join(invalid_fields)}. "
                f"Updatable fields: {', '.join(sorted(_UPDATABLE_FIELDS))}."
            )

        target_id = entry_id.strip()
        store = self._load_store()
        entries: list[dict[str, Any]] = store["entries"]

        target_index: int | None = None
        for idx, entry in enumerate(entries):
            if entry.get("id") == target_id:
                target_index = idx
                break

        if target_index is None:
            raise EntryNotFoundError(f"No entry found with ID: {target_id!r}.")

        merged = dict(entries[target_index])
        merged.update(updates)
        validated = self.validate_entry(merged)
        validated["id"] = target_id
        validated["created_at"] = entries[target_index].get("created_at", _utc_now_iso())
        validated["updated_at"] = _utc_now_iso()

        new_fp = _entry_fingerprint(validated)
        for idx, existing in enumerate(entries):
            if idx != target_index and _entry_fingerprint(existing) == new_fp:
                raise DuplicateEntryError(
                    f"Updating entry {target_id!r} would duplicate existing entry "
                    f"{existing.get('id')!r}."
                )

        entries[target_index] = validated
        self._write_store_atomic(store)
        logger.info("Updated activity entry %s.", target_id)
        return dict(validated)

    def delete_entry(self, entry_id: str) -> dict[str, Any]:
        """Delete an entry by ID and return the deleted record.

        Raises:
            ValidationError: If ``entry_id`` is blank.
            EntryNotFoundError: If no entry matches ``entry_id``.
            StorageError: If reading or writing storage fails.
        """
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise ValidationError("entry_id must be a non-empty string.")

        target_id = entry_id.strip()
        store = self._load_store()
        entries: list[dict[str, Any]] = store["entries"]

        for idx, entry in enumerate(entries):
            if entry.get("id") == target_id:
                removed = entries.pop(idx)
                self._write_store_atomic(store)
                logger.info("Deleted activity entry %s.", target_id)
                return dict(removed)

        raise EntryNotFoundError(f"No entry found with ID: {target_id!r}.")

    def get_statistics(
        self,
        entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compute aggregate statistics across all entries (or a provided subset)."""
        records = self.get_all_entries() if entries is None else entries
        total_entries = len(records)
        total_minutes = sum(int(item.get("time_spent_minutes", 0)) for item in records)

        category_counts = Counter(str(item.get("category", "Unknown")) for item in records)
        status_counts = Counter(str(item.get("status", "Unknown")) for item in records)

        tech_counts: Counter[str] = Counter()
        tech_display: dict[str, str] = {}
        projects: set[str] = set()
        dates: set[str] = set()

        for item in records:
            if item.get("date"):
                dates.add(str(item["date"]))
            project = item.get("project")
            if project:
                projects.add(str(project))
            for tech in item.get("technologies", []):
                key = str(tech).lower()
                tech_display.setdefault(key, str(tech))
                tech_counts[key] += 1

        by_technology = {
            tech_display[key]: count
            for key, count in tech_counts.most_common()
        }

        return {
            "total_entries": total_entries,
            "completed_entries": status_counts.get("Completed", 0),
            "active_days": len(dates),
            "total_time_minutes": total_minutes,
            "total_time_hours": round(total_minutes / 60, 2),
            "by_category": dict(category_counts.most_common()),
            "by_status": dict(status_counts.most_common()),
            "by_technology": by_technology,
            "projects": sorted(projects),
        }


# ---------------------------------------------------------------------------
# CLI Helpers
# ---------------------------------------------------------------------------


def _parse_tech_csv(raw: str) -> list[str]:
    """Split a comma-separated technology string into a clean list."""
    if not raw.strip():
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _prompt_with_default(prompt_text: str, default: str = "") -> str:
    """Prompt the user on stdin with an optional default value."""
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt_text}{suffix}: ").strip()
    return answer if answer else default


def _prompt_choice(label: str, choices: tuple[str, ...], default: str) -> str:
    """Prompt the user to pick a valid choice by number or exact name."""
    print(f"\nSelect {label}:")
    for idx, option in enumerate(choices, start=1):
        marker = " (default)" if option == default else ""
        print(f"  {idx}. {option}{marker}")

    while True:
        raw = input(f"{label} [1-{len(choices)} or name, default={default}]: ").strip()
        if not raw:
            return default
        if raw.isdigit():
            pos = int(raw)
            if 1 <= pos <= len(choices):
                return choices[pos - 1]
        for option in choices:
            if option.lower() == _collapse_spaces(raw).lower():
                return option
        print(f"Invalid selection. Enter a number 1-{len(choices)} or one of: {', '.join(choices)}.")


def _prompt_minutes() -> int:
    """Prompt for non-negative integer time spent in minutes."""
    while True:
        raw = input("Time spent (minutes) [0]: ").strip()
        if not raw:
            return 0
        try:
            minutes = int(raw)
            if minutes < 0:
                print("Time spent cannot be negative. Please try again.")
                continue
            return minutes
        except ValueError:
            print("Please enter a valid whole number (e.g., 45).")


def _format_entry_detail(entry: dict[str, Any]) -> str:
    """Format a single activity entry for readable terminal display."""
    techs = ", ".join(entry.get("technologies", [])) or "None"
    project = entry.get("project") or "None"
    description = entry.get("description") or "None"
    return "\n".join(
        [
            f"ID:          {entry['id']}",
            f"Date:        {entry['date']}",
            f"Title:       {entry['title']}",
            f"Category:    {entry['category']}",
            f"Status:      {entry['status']}",
            f"Time Spent:  {entry['time_spent_minutes']} min",
            f"Project:     {project}",
            f"Tech Used:   {techs}",
            f"Description: {description}",
        ]
    )


def _handle_add(tracker: ProgressTracker, args: argparse.Namespace, default_date: str) -> int:
    """Handle the ``add`` subcommand in flag or interactive mode."""
    interactive = args.title is None or args.category is None

    if interactive:
        print("=== Add Genuine Progress Entry ===")
        entry_date = args.date or _prompt_with_default("Date (YYYY-MM-DD)", default_date)
        title = args.title if args.title is not None else _prompt_with_default("Task title")
        description = (
            args.description
            if args.description is not None
            else _prompt_with_default("Description (optional)")
        )
        category = args.category or _prompt_choice("Category", ALLOWED_CATEGORIES, "Coding")
        if args.technologies is not None:
            technologies = _parse_tech_csv(args.technologies)
        else:
            technologies = _parse_tech_csv(
                _prompt_with_default("Technologies (comma-separated, optional)")
            )
        status = args.status or _prompt_choice("Status", ALLOWED_STATUSES, "Completed")
        time_spent = (
            args.time_spent if args.time_spent is not None else _prompt_minutes()
        )
        project = (
            args.project
            if args.project is not None
            else _prompt_with_default("Project name (optional)")
        )
    else:
        entry_date = args.date or default_date
        title = args.title
        description = args.description or ""
        category = args.category
        technologies = _parse_tech_csv(args.technologies or "")
        status = args.status or "Completed"
        time_spent = args.time_spent if args.time_spent is not None else 0
        project = args.project

    entry = tracker.add_entry(
        entry_date=entry_date,
        title=title,
        description=description,
        category=category,
        technologies=technologies,
        status=status,
        time_spent_minutes=time_spent,
        project=project or None,
    )
    print("\nEntry saved successfully:")
    print(_format_entry_detail(entry))
    return 0


def _handle_list(tracker: ProgressTracker, args: argparse.Namespace) -> int:
    """Handle the ``list`` subcommand."""
    if args.date:
        entries = tracker.get_entries_by_date(args.date)
    elif args.start_date or args.end_date:
        if not (args.start_date and args.end_date):
            print("Error: --start-date and --end-date must be provided together.", file=sys.stderr)
            return 2
        entries = tracker.get_entries_by_date_range(args.start_date, args.end_date)
    else:
        entries = tracker.get_all_entries()

    if args.category:
        canonical_category = _normalize_category(args.category)
        entries = [item for item in entries if item.get("category") == canonical_category]

    if args.status:
        canonical_status = _normalize_status(args.status)
        entries = [item for item in entries if item.get("status") == canonical_status]

    if not entries:
        print("No activity entries found.")
        return 0

    print(f"Found {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}:\n")
    for entry in entries:
        techs = ", ".join(entry.get("technologies", [])) or "-"
        project = entry.get("project") or "-"
        print(
            f"[{entry['id']}] {entry['date']} | {entry['category']} | "
            f"{entry['status']} | {entry['time_spent_minutes']}m | "
            f"{entry['title']} (project: {project}; tech: {techs})"
        )
    return 0


def _handle_stats(tracker: ProgressTracker) -> int:
    """Handle the ``stats`` subcommand."""
    stats = tracker.get_statistics()
    print("=== Progress Statistics ===")
    print(f"Total entries:     {stats['total_entries']}")
    print(f"Completed entries: {stats['completed_entries']}")
    print(f"Active days:       {stats['active_days']}")
    print(
        f"Total time spent:  {stats['total_time_minutes']} min "
        f"({stats['total_time_hours']} hrs)"
    )

    if stats["by_category"]:
        print("\nBy Category:")
        for category, count in stats["by_category"].items():
            print(f"  - {category}: {count}")

    if stats["by_status"]:
        print("\nBy Status:")
        for status, count in stats["by_status"].items():
            print(f"  - {status}: {count}")

    if stats["by_technology"]:
        print("\nTechnologies Used:")
        for tech, count in stats["by_technology"].items():
            print(f"  - {tech}: {count}")

    if stats["projects"]:
        print(f"\nProjects: {', '.join(stats['projects'])}")
    return 0


def _handle_show(tracker: ProgressTracker, entry_id: str) -> int:
    """Handle the ``show ENTRY_ID`` subcommand."""
    entry = tracker.get_entry_by_id(entry_id)
    if entry is None:
        print(f"Entry not found: {entry_id}", file=sys.stderr)
        return 1
    print(_format_entry_detail(entry))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="python -m automation.progress_tracker",
        description="Track genuine coding and learning progress in learning_log.json.",
    )
    parser.add_argument(
        "--file",
        type=Path,
        default=LEARNING_LOG_PATH,
        help="Optional path to a custom JSON log file.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    add_parser = subparsers.add_parser("add", help="Add a new progress entry.")
    add_parser.add_argument("--date", help="Date in YYYY-MM-DD format.")
    add_parser.add_argument("--title", help="Task title.")
    add_parser.add_argument("--description", help="Detailed description.")
    add_parser.add_argument("--category", help=f"One of: {', '.join(ALLOWED_CATEGORIES)}.")
    add_parser.add_argument("--technologies", help="Comma-separated technologies.")
    add_parser.add_argument("--status", help=f"One of: {', '.join(ALLOWED_STATUSES)}.")
    add_parser.add_argument("--time-spent", type=int, help="Minutes spent (>= 0).")
    add_parser.add_argument("--project", help="Optional project name.")

    list_parser = subparsers.add_parser("list", help="List stored progress entries.")
    list_parser.add_argument("--date", help="Filter by exact date (YYYY-MM-DD).")
    list_parser.add_argument("--start-date", help="Range start date (YYYY-MM-DD).")
    list_parser.add_argument("--end-date", help="Range end date (YYYY-MM-DD).")
    list_parser.add_argument("--category", help="Filter by category.")
    list_parser.add_argument("--status", help="Filter by completion status.")

    subparsers.add_parser("stats", help="Show aggregate progress statistics.")

    show_parser = subparsers.add_parser("show", help="Show details for one entry.")
    show_parser.add_argument("entry_id", help="Unique ID of the activity entry.")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the progress tracker."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        settings = load_config()
        configure_logging(
            level=settings.log_level,
            log_file=None,
            secret_values=(settings.github_token,) if settings.github_token else (),
        )
        default_date = datetime.now(settings.tzinfo).date().isoformat()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    tracker = ProgressTracker(storage_path=args.file)

    try:
        if args.command == "add":
            return _handle_add(tracker, args, default_date)
        if args.command == "list":
            return _handle_list(tracker, args)
        if args.command == "stats":
            return _handle_stats(tracker)
        if args.command == "show":
            return _handle_show(tracker, args.entry_id)
        parser.error(f"Unknown command: {args.command}")
    except ProgressTrackerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nOperation cancelled.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
