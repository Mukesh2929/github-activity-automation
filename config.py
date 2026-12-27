"""Centralized configuration and logging setup for GitHub Activity Automation.

Loads settings from environment variables (and optionally a local ``.env`` file
via ``python-dotenv``), validates types and allowed values, and ensures secrets
such as ``GITHUB_TOKEN`` are never exposed in logs, repr output, or errors.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Project Directory Paths
# ---------------------------------------------------------------------------

BASE_DIR: Final[Path] = Path(__file__).resolve().parent
AUTOMATION_DIR: Final[Path] = BASE_DIR / "automation"
DATA_DIR: Final[Path] = BASE_DIR / "data"
LEARNING_LOG_PATH: Final[Path] = DATA_DIR / "learning_log.json"
REPORTS_DIR: Final[Path] = BASE_DIR / "reports"
DAILY_REPORTS_DIR: Final[Path] = REPORTS_DIR / "daily"
WEEKLY_REPORTS_DIR: Final[Path] = REPORTS_DIR / "weekly"
LOGS_DIR: Final[Path] = BASE_DIR / "logs"
DEFAULT_ENV_FILE: Final[Path] = BASE_DIR / ".env"
DEFAULT_LOG_FILE: Final[Path] = LOGS_DIR / "automation.log"

# ---------------------------------------------------------------------------
# Validation Constants
# ---------------------------------------------------------------------------

SUPPORTED_LOG_LEVELS: Final[frozenset[str]] = frozenset(
    {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
)
_TRUE_VALUES: Final[frozenset[str]] = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES: Final[frozenset[str]] = frozenset({"false", "0", "no", "off"})
_REPO_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]+$"
)
_GIT_REF_SAFE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._/-]*$"
)
_TOKEN_REDACTION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)


class ConfigError(ValueError):
    """Raised when one or more configuration values are invalid."""


# ---------------------------------------------------------------------------
# Secret Redaction & Logging
# ---------------------------------------------------------------------------


class SecretRedactionFilter(logging.Filter):
    """Logging filter that masks sensitive token values in log messages."""

    def __init__(self, secret_values: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secret_values = tuple(val for val in secret_values if val)

    def _redact(self, text: str) -> str:
        sanitized = _TOKEN_REDACTION_PATTERN.sub("[REDACTED_TOKEN]", text)
        for secret in self._secret_values:
            if secret in sanitized:
                sanitized = sanitized.replace(secret, "[REDACTED_TOKEN]")
        return sanitized

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
        except Exception:
            return True

        redacted = self._redact(formatted)
        if redacted != formatted:
            record.msg = redacted
            record.args = ()
        return True


def configure_logging(
    level: str = "INFO",
    *,
    log_file: Path | None = DEFAULT_LOG_FILE,
    secret_values: tuple[str, ...] = (),
    logger_name: str = "github_activity_automation",
) -> logging.Logger:
    """Configure and return a logger with secret redaction enabled.

    Args:
        level: One of DEBUG, INFO, WARNING, ERROR, CRITICAL.
        log_file: Optional path for file logging. Pass ``None`` for console only.
        secret_values: Optional explicit secrets to scrub from emitted records.
        logger_name: Name of the logger to configure.

    Returns:
        Configured ``logging.Logger`` instance.

    Raises:
        ConfigError: If ``level`` is not a supported log level.
    """
    normalized_level = parse_log_level(level)
    logger = logging.getLogger(logger_name)
    logger.setLevel(getattr(logging, normalized_level))
    logger.propagate = False

    # Avoid duplicating handlers if called multiple times.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = SecretRedactionFilter(secret_values=secret_values)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)
    logger.addHandler(stream_handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        logger.addHandler(file_handler)

    return logger


# ---------------------------------------------------------------------------
# Parsing & Validation Helpers
# ---------------------------------------------------------------------------


def _clean_optional_str(value: str | None) -> str | None:
    """Strip whitespace and convert empty strings to ``None``."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def parse_bool(value: str | bool | None, *, default: bool = False, name: str = "AUTO_PUSH") -> bool:
    """Parse and validate a boolean configuration value.

    Accepted truthy strings (case-insensitive): ``true``, ``1``, ``yes``, ``on``.
    Accepted falsy strings (case-insensitive): ``false``, ``0``, ``no``, ``off``.

    Raises:
        ConfigError: If ``value`` cannot be parsed as a boolean.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized == "":
        return default
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ConfigError(
        f"Invalid boolean value for {name}: {value!r}. "
        "Use one of: true, false, 1, 0, yes, no, on, off."
    )


def parse_log_level(value: str | None, *, default: str = "INFO") -> str:
    """Validate and normalize a logging level name.

    Raises:
        ConfigError: If ``value`` is not in ``SUPPORTED_LOG_LEVELS``.
    """
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().upper()
    if normalized not in SUPPORTED_LOG_LEVELS:
        allowed = ", ".join(sorted(SUPPORTED_LOG_LEVELS))
        raise ConfigError(
            f"Invalid LOG_LEVEL: {value!r}. Supported values are: {allowed}."
        )
    return normalized


def parse_timezone(value: str | None, *, default: str = "UTC") -> str:
    """Validate an IANA timezone name using ``zoneinfo.ZoneInfo``.

    Raises:
        ConfigError: If the timezone name is invalid or timezone data is missing.
    """
    tz_name = default if (value is None or value.strip() == "") else value.strip()
    try:
        ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(
            f"Invalid or unavailable TIMEZONE: {tz_name!r}. "
            "Use a valid IANA timezone (e.g., UTC, Asia/Kolkata, America/New_York) "
            "and ensure 'tzdata' is installed on Windows."
        ) from exc
    except Exception as exc:
        raise ConfigError(
            f"Invalid TIMEZONE value: {tz_name!r}."
        ) from exc
    return tz_name


def parse_repository(value: str | None) -> str | None:
    """Validate optional ``GITHUB_REPOSITORY`` in ``owner/repo`` format.

    Raises:
        ConfigError: If provided and not matching ``owner/repo``.
    """
    repo = _clean_optional_str(value)
    if repo is None:
        return None
    if not _REPO_PATTERN.fullmatch(repo):
        raise ConfigError(
            f"Invalid GITHUB_REPOSITORY: {repo!r}. Expected format: 'owner/repo'."
        )
    return repo


def parse_git_name(value: str | None, *, default: str, name: str) -> str:
    """Validate a Git branch or remote name against unsafe characters.

    Raises:
        ConfigError: If the name contains whitespace, shell metacharacters, or
            starts with a dash (which could be misinterpreted as a CLI flag).
    """
    cleaned = _clean_optional_str(value)
    if cleaned is None:
        return default
    if ".." in cleaned or not _GIT_REF_SAFE_PATTERN.fullmatch(cleaned):
        raise ConfigError(
            f"Invalid {name}: {cleaned!r}. "
            "Must start with an alphanumeric character and avoid spaces, '..', or leading '-'."
        )
    return cleaned


# ---------------------------------------------------------------------------
# Settings Dataclass & Loader
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """Immutable, validated application settings."""

    github_token: str | None = field(default=None, repr=False)
    github_repository: str | None = None
    git_branch: str = "main"
    git_remote: str = "origin"
    auto_push: bool = False
    log_level: str = "INFO"
    timezone: str = "UTC"

    @property
    def tzinfo(self) -> ZoneInfo:
        """Return the resolved ``ZoneInfo`` object for ``timezone``."""
        return ZoneInfo(self.timezone)

    @property
    def has_github_token(self) -> bool:
        """Return True if a non-empty GitHub token is configured."""
        return bool(self.github_token)

    @property
    def has_github_credentials(self) -> bool:
        """Return True when both token and repository are configured."""
        return bool(self.github_token and self.github_repository)

    def validate_for_github_api(self) -> None:
        """Verify GitHub API credentials exist before making authenticated calls.

        Local progress tracking and report generation do not require this.
        """
        missing: list[str] = []
        if not self.github_token:
            missing.append("GITHUB_TOKEN")
        if not self.github_repository:
            missing.append("GITHUB_REPOSITORY")
        if missing:
            names = ", ".join(missing)
            raise ConfigError(
                f"GitHub API operation requires missing setting(s): {names}."
            )

    def safe_summary(self) -> dict[str, str | bool | None]:
        """Return a log-safe dictionary representation without secret values."""
        return {
            "github_token": "[CONFIGURED]" if self.github_token else None,
            "github_repository": self.github_repository,
            "git_branch": self.git_branch,
            "git_remote": self.git_remote,
            "auto_push": self.auto_push,
            "log_level": self.log_level,
            "timezone": self.timezone,
        }


def load_config(
    env_file: Path | None = DEFAULT_ENV_FILE,
    *,
    environ: Mapping[str, str] | None = None,
    load_env_file: bool = True,
) -> Settings:
    """Load and validate application settings.

    Precedence: existing environment variables take priority over values in
    ``.env`` (``override=False``), ensuring GitHub Actions secrets always
    override any local file.

    Args:
        env_file: Path to the ``.env`` file to load when ``load_env_file`` is True.
        environ: Optional mapping to read variables from (defaults to ``os.environ``).
            Passing an explicit mapping skips loading ``env_file`` unless desired.
        load_env_file: Set to ``False`` to skip ``python-dotenv`` file loading.

    Returns:
        Validated immutable ``Settings`` instance.

    Raises:
        ConfigError: If any configured value fails validation.
    """
    if load_env_file and environ is None and env_file is not None and env_file.is_file():
        load_dotenv(dotenv_path=env_file, override=False)

    source: Mapping[str, str] = os.environ if environ is None else environ

    # Never log or echo raw token values anywhere during parsing or validation.
    raw_token = _clean_optional_str(source.get("GITHUB_TOKEN"))
    github_repository = parse_repository(source.get("GITHUB_REPOSITORY"))
    git_branch = parse_git_name(
        source.get("GIT_BRANCH"), default="main", name="GIT_BRANCH"
    )
    git_remote = parse_git_name(
        source.get("GIT_REMOTE"), default="origin", name="GIT_REMOTE"
    )
    auto_push = parse_bool(source.get("AUTO_PUSH"), default=False, name="AUTO_PUSH")
    log_level = parse_log_level(source.get("LOG_LEVEL"), default="INFO")
    timezone = parse_timezone(source.get("TIMEZONE"), default="UTC")

    return Settings(
        github_token=raw_token,
        github_repository=github_repository,
        git_branch=git_branch,
        git_remote=git_remote,
        auto_push=auto_push,
        log_level=log_level,
        timezone=timezone,
    )


def _main() -> int:
    """CLI entry point to validate configuration and print a safe summary."""
    try:
        settings = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    logger = configure_logging(
        level=settings.log_level,
        log_file=None,
        secret_values=(settings.github_token,) if settings.github_token else (),
    )
    logger.info("Configuration loaded and validated successfully.")
    for key, value in settings.safe_summary().items():
        logger.info("%s = %s", key, value)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
