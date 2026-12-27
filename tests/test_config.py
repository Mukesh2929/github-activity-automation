"""Unit tests for Phase 2 configuration loading and validation."""

from __future__ import annotations

import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import config
from config import (
    ConfigError,
    SecretRedactionFilter,
    Settings,
    configure_logging,
    load_config,
    parse_bool,
    parse_log_level,
    parse_timezone,
)


def test_default_configuration_values() -> None:
    """Missing optional environment variables fall back to safe defaults."""
    settings = load_config(environ={}, load_env_file=False)

    assert settings.github_token is None
    assert settings.github_repository is None
    assert settings.git_branch == "main"
    assert settings.git_remote == "origin"
    assert settings.auto_push is False
    assert settings.log_level == "INFO"
    assert settings.timezone == "UTC"
    assert settings.tzinfo == ZoneInfo("UTC")
    assert settings.has_github_token is False
    assert settings.has_github_credentials is False


def test_local_mode_works_without_github_credentials() -> None:
    """Local config loads cleanly without token/repo, while API guard rejects them."""
    settings = load_config(
        environ={"LOG_LEVEL": "debug", "TIMEZONE": "Asia/Kolkata"},
        load_env_file=False,
    )

    assert settings.log_level == "DEBUG"
    assert settings.timezone == "Asia/Kolkata"
    assert settings.has_github_credentials is False

    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        settings.validate_for_github_api()


def test_custom_valid_configuration() -> None:
    """All supported variables parse and normalize correctly."""
    fake_token = "ghp_ExamplePlaceholderValueForUnitTestOnly1234"
    settings = load_config(
        environ={
            "GITHUB_TOKEN": f"  {fake_token}  ",
            "GITHUB_REPOSITORY": "octocat/github-activity-automation",
            "GIT_BRANCH": "develop",
            "GIT_REMOTE": "upstream",
            "AUTO_PUSH": "Yes",
            "LOG_LEVEL": "warning",
            "TIMEZONE": "America/New_York",
        },
        load_env_file=False,
    )

    assert settings.github_token == fake_token
    assert settings.github_repository == "octocat/github-activity-automation"
    assert settings.git_branch == "develop"
    assert settings.git_remote == "upstream"
    assert settings.auto_push is True
    assert settings.log_level == "WARNING"
    assert settings.timezone == "America/New_York"
    assert settings.tzinfo == ZoneInfo("America/New_York")
    assert settings.has_github_credentials is True

    # Ensure no error is raised when API credentials exist.
    settings.validate_for_github_api()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
        (None, False),
        (True, True),
        (False, False),
    ],
)
def test_parse_bool_valid(raw: str | bool | None, expected: bool) -> None:
    assert parse_bool(raw) is expected


@pytest.mark.parametrize("raw", ["maybe", "2", "enabled", "truthy"])
def test_parse_bool_invalid(raw: str) -> None:
    with pytest.raises(ConfigError, match="AUTO_PUSH"):
        parse_bool(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("debug", "DEBUG"),
        ("INFO", "INFO"),
        (" warning ", "WARNING"),
        ("Error", "ERROR"),
        ("critical", "CRITICAL"),
        ("", "INFO"),
        (None, "INFO"),
    ],
)
def test_parse_log_level_valid(raw: str | None, expected: str) -> None:
    assert parse_log_level(raw) == expected


@pytest.mark.parametrize("raw", ["TRACE", "VERBOSE", "WARN", "FATAL"])
def test_parse_log_level_invalid(raw: str) -> None:
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        parse_log_level(raw)


@pytest.mark.parametrize("tz_name", ["UTC", "Asia/Kolkata", "America/New_York", "Europe/London"])
def test_parse_timezone_valid(tz_name: str) -> None:
    assert parse_timezone(tz_name) == tz_name


@pytest.mark.parametrize("tz_name", ["Mars/Olympus", "Invalid/Zone", "NotATimezone"])
def test_parse_timezone_invalid(tz_name: str) -> None:
    with pytest.raises(ConfigError, match="TIMEZONE"):
        parse_timezone(tz_name)


@pytest.mark.parametrize("repo", ["no-slash", "owner/repo/extra", "-bad/repo", "owner/"])
def test_invalid_repository_rejected(repo: str) -> None:
    with pytest.raises(ConfigError, match="GITHUB_REPOSITORY"):
        load_config(environ={"GITHUB_REPOSITORY": repo}, load_env_file=False)


@pytest.mark.parametrize("branch", ["-force", "bad branch", "main..hack"])
def test_invalid_git_branch_rejected(branch: str) -> None:
    with pytest.raises(ConfigError, match="GIT_BRANCH"):
        load_config(environ={"GIT_BRANCH": branch}, load_env_file=False)


def test_secret_token_never_exposed() -> None:
    """Tokens must never appear in repr(), safe_summary(), or log output."""
    secret = "ghp_SuperSecretUnitTestTokenValue9876543210"
    settings = Settings(github_token=secret, github_repository="octocat/demo")

    assert secret not in repr(settings)
    summary = settings.safe_summary()
    assert summary["github_token"] == "[CONFIGURED]"
    assert secret not in str(summary)

    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Using token %s for request",
        args=(secret,),
        exc_info=None,
    )
    redactor = SecretRedactionFilter(secret_values=(secret,))
    assert redactor.filter(record) is True
    assert secret not in record.getMessage()
    assert "[REDACTED_TOKEN]" in record.getMessage()


def test_load_config_reads_dotenv_without_overriding_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Existing environment variables take precedence over values in .env."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GIT_BRANCH=from-dotenv\nTIMEZONE=Asia/Kolkata\nAUTO_PUSH=true\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("GIT_BRANCH", "from-os-env")
    monkeypatch.delenv("TIMEZONE", raising=False)
    monkeypatch.delenv("AUTO_PUSH", raising=False)

    settings = load_config(env_file=env_file, load_env_file=True)

    assert settings.git_branch == "from-os-env"
    assert settings.timezone == "Asia/Kolkata"
    assert settings.auto_push is True


def test_configure_logging_writes_redacted_file(tmp_path: Path) -> None:
    """File logging creates the log file and scrubs secrets."""
    secret = "github_pat_TestOnlyRedactionValue1234567890"
    log_path = tmp_path / "test_automation.log"
    logger = configure_logging(
        level="INFO",
        log_file=log_path,
        secret_values=(secret,),
        logger_name="test_phase2_logger",
    )
    logger.info("Attempted auth with %s", secret)
    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
        logger.removeHandler(handler)

    content = log_path.read_text(encoding="utf-8")
    assert secret not in content
    assert "[REDACTED_TOKEN]" in content


def test_project_paths_exist() -> None:
    """Core directory constants point to the existing Phase 1 structure."""
    assert config.BASE_DIR.name == "github-activity-automation"
    assert config.AUTOMATION_DIR.is_dir()
    assert config.DATA_DIR.is_dir()
    assert config.DAILY_REPORTS_DIR.is_dir()
    assert config.WEEKLY_REPORTS_DIR.is_dir()
    assert config.LOGS_DIR.is_dir()
