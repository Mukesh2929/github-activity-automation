"""Safe Git automation module built on ``subprocess`` without ``shell=True``.

Provides the :class:`GitAutomation` class for repository validation, status
inspection, selective staging with sensitive-file and path-traversal guards,
factual commit message generation, and explicitly confirmed remote operations.
Never runs destructive Git commands, never force-pushes, and never stages all
files automatically.
"""

from __future__ import annotations

import argparse
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Final

from config import (
    BASE_DIR,
    ConfigError,
    configure_logging,
    load_config,
    parse_git_name,
)

logger = logging.getLogger("github_activity_automation.git_automation")

# ---------------------------------------------------------------------------
# Security & Pattern Constants
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT_SECONDS: Final[int] = 30
_TOKEN_REDACTION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_URL_CREDENTIAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(https?://)[^/@\s]+@"
)

# Exact filenames (case-insensitive) blocked from staging.
_SENSITIVE_FILENAMES: Final[frozenset[str]] = frozenset(
    {
        ".env",
        ".git-credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        "token.json",
        "token.txt",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)
# Safe template names explicitly permitted even though they start with `.env.`.
_SAFE_ENV_TEMPLATES: Final[frozenset[str]] = frozenset(
    {".env.example", ".env.template", ".env.sample"}
)
_SENSITIVE_SUFFIXES: Final[tuple[str, ...]] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".ppk",
    ".secret",
    ".token",
)
_SENSITIVE_PREFIX_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^\.env\..+", re.IGNORECASE),
    re.compile(r"^client_secret.*\.json$", re.IGNORECASE),
    re.compile(r"^service[-_]account.*\.json$", re.IGNORECASE),
)

_FIELD_SEP: Final[str] = "\x1f"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class GitAutomationError(Exception):
    """Base exception for Git automation errors."""


class GitNotInstalledError(GitAutomationError):
    """Raised when the ``git`` executable is not available in ``PATH``."""


class InvalidRepositoryError(GitAutomationError):
    """Raised when a target path does not exist or is not a Git repository."""


class PathValidationError(GitAutomationError, ValueError):
    """Raised when a file path is invalid or escapes the repository boundary."""


class SensitiveFileError(GitAutomationError):
    """Raised when attempting to stage a file that may contain secrets."""


class EmptyCommitError(GitAutomationError):
    """Raised when attempting to commit with no staged changes."""


class ConfirmationRequiredError(GitAutomationError):
    """Raised when a remote operation is invoked without explicit confirmation."""


class RemoteError(GitAutomationError):
    """Raised when a Git remote is missing or a network operation fails."""


class AuthenticationError(GitAutomationError):
    """Raised when Git remote authentication fails."""


class MergeConflictError(GitAutomationError):
    """Raised when a pull/merge encounters conflicts or non-fast-forward divergence."""


class GitTimeoutError(GitAutomationError):
    """Raised when a Git subprocess command exceeds its timeout."""


class GitCommandError(GitAutomationError):
    """Raised when a Git subprocess exits with an unexpected non-zero status."""

    def __init__(self, message: str, *, returncode: int = 1) -> None:
        super().__init__(message)
        self.returncode = returncode


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _redact_sensitive_text(text: str) -> str:
    """Scrub tokens and embedded URL credentials from Git command output."""
    sanitized = _TOKEN_REDACTION_PATTERN.sub("[REDACTED_TOKEN]", text)
    sanitized = _URL_CREDENTIAL_PATTERN.sub(r"\1[REDACTED]@", sanitized)
    return sanitized


def is_sensitive_path(rel_path: str | Path) -> bool:
    """Return True if ``rel_path`` matches a known sensitive filename or pattern."""
    name = Path(rel_path).name
    name_lower = name.lower()

    if name_lower in _SAFE_ENV_TEMPLATES:
        return False
    if name_lower in _SENSITIVE_FILENAMES:
        return True
    if name_lower.endswith(_SENSITIVE_SUFFIXES):
        return True
    return any(pattern.fullmatch(name) for pattern in _SENSITIVE_PREFIX_PATTERNS)


def _classify_git_error(args: list[str], stderr: str, stdout: str, returncode: int) -> GitAutomationError:
    """Map raw Git command failure text into a specific, actionable exception."""
    combined = _redact_sensitive_text(f"{stderr}\n{stdout}".strip())
    lower = combined.lower()
    cmd_label = " ".join(args[:2]) if args else "git"

    if any(
        marker in lower
        for marker in (
            "authentication failed",
            "could not read username",
            "permission denied (publickey)",
            "invalid username or password",
            "repository not found",
            "returned error: 401",
            "returned error: 403",
        )
    ):
        return AuthenticationError(
            f"Git authentication failed during '{cmd_label}'. "
            "Check your GitHub credentials or SSH/PAT setup. "
            f"Details: {combined}"
        )

    if any(
        marker in lower
        for marker in (
            "conflict",
            "automatic merge failed",
            "not possible to fast-forward",
            "divergent branches",
            "non-fast-forward",
        )
    ):
        return MergeConflictError(
            f"Merge conflict or branch divergence detected during '{cmd_label}'. "
            "Manual resolution is required; no local changes were discarded. "
            f"Details: {combined}"
        )

    if any(
        marker in lower
        for marker in (
            "could not resolve host",
            "failed to connect",
            "connection timed out",
            "network is unreachable",
            "does not appear to be a git repository",
            "no such remote",
            "unable to access",
        )
    ):
        return RemoteError(
            f"Git remote/network error during '{cmd_label}': {combined}"
        )

    return GitCommandError(
        f"Git command '{cmd_label}' failed (exit {returncode}): {combined or 'No error output.'}",
        returncode=returncode,
    )


def _parse_porcelain_v2_z(output: str) -> dict[str, Any]:
    """Parse ``git status --porcelain=v2 --branch -z`` output safely."""
    branch: str | None = None
    is_detached = False
    upstream: str | None = None
    ahead = 0
    behind = 0

    staged: list[str] = []
    modified: list[str] = []
    added: list[str] = []
    deleted: list[str] = []
    untracked: list[str] = []
    conflicts: list[str] = []

    tokens = output.split("\0")
    idx = 0
    while idx < len(tokens):
        record = tokens[idx]
        idx += 1
        if not record:
            continue

        if record.startswith("# "):
            if record.startswith("# branch.head "):
                head_value = record.removeprefix("# branch.head ").strip()
                if head_value == "(detached)":
                    is_detached = True
                    branch = None
                else:
                    branch = head_value
            elif record.startswith("# branch.upstream "):
                upstream = record.removeprefix("# branch.upstream ").strip() or None
            elif record.startswith("# branch.ab "):
                parts = record.removeprefix("# branch.ab ").strip().split()
                for part in parts:
                    if part.startswith("+"):
                        ahead = int(part[1:])
                    elif part.startswith("-"):
                        behind = int(part[1:])
            continue

        if record.startswith("? "):
            untracked.append(record[2:])
            continue

        if record.startswith("u "):
            parts = record.split(" ", 10)
            if len(parts) >= 11:
                conflicts.append(parts[10])
            continue

        if record.startswith("1 "):
            parts = record.split(" ", 8)
            if len(parts) >= 9:
                xy, path = parts[1], parts[8]
                _categorize_xy(xy, path, staged, modified, added, deleted)
            continue

        if record.startswith("2 "):
            parts = record.split(" ", 9)
            if len(parts) >= 10:
                xy, path = parts[1], parts[9]
                _categorize_xy(xy, path, staged, modified, added, deleted)
            # Porcelain v2 rename/copy entries include a following NUL-separated orig path.
            if idx < len(tokens):
                idx += 1

    return {
        "branch": branch,
        "is_detached": is_detached,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "staged": sorted(set(staged)),
        "modified": sorted(set(modified)),
        "added": sorted(set(added)),
        "deleted": sorted(set(deleted)),
        "untracked": sorted(set(untracked)),
        "conflicts": sorted(set(conflicts)),
    }


def _categorize_xy(
    xy: str,
    path: str,
    staged: list[str],
    modified: list[str],
    added: list[str],
    deleted: list[str],
) -> None:
    """Place a porcelain v2 entry into index/worktree change buckets."""
    if len(xy) < 2:
        return
    x_status, y_status = xy[0], xy[1]
    if x_status != ".":
        staged.append(path)
    if x_status == "M" or y_status == "M":
        modified.append(path)
    if x_status == "A" or y_status == "A":
        added.append(path)
    if x_status == "D" or y_status == "D":
        deleted.append(path)


# ---------------------------------------------------------------------------
# GitAutomation
# ---------------------------------------------------------------------------


class GitAutomation:
    """Safe wrapper around Git CLI operations for a local repository.

    Args:
        repo_path: Path to an existing local Git repository. Defaults to the
            project root directory from :mod:`config`.
        default_remote: Default remote name (defaults to ``GIT_REMOTE`` or ``origin``).
        default_branch: Default branch name (defaults to ``GIT_BRANCH`` or ``main``).
        timeout_seconds: Maximum runtime per Git subprocess call.
    """

    def __init__(
        self,
        repo_path: Path | str = BASE_DIR,
        *,
        default_remote: str | None = None,
        default_branch: str | None = None,
        timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.repo_path = Path(repo_path).resolve()
        self.timeout_seconds = timeout_seconds

        if default_remote is None or default_branch is None:
            try:
                settings = load_config()
                resolved_remote = default_remote or settings.git_remote
                resolved_branch = default_branch or settings.git_branch
            except ConfigError:
                resolved_remote = default_remote or "origin"
                resolved_branch = default_branch or "main"
        else:
            resolved_remote = default_remote
            resolved_branch = default_branch

        self.default_remote = parse_git_name(resolved_remote, default="origin", name="GIT_REMOTE")
        self.default_branch = parse_git_name(resolved_branch, default="main", name="GIT_BRANCH")

    # ------------------------------------------------------------------
    # Subprocess Runner
    # ------------------------------------------------------------------

    def check_git_installed(self) -> str:
        """Verify ``git`` is installed and return its executable path.

        Raises:
            GitNotInstalledError: If ``git`` cannot be found on ``PATH``.
        """
        git_executable = shutil.which("git")
        if not git_executable:
            raise GitNotInstalledError(
                "Git is not installed or not available in PATH. "
                "Install Git for Windows (e.g., 'winget install --id Git.Git -e') "
                "and restart your terminal."
            )
        return git_executable

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute a Git command safely with ``shell=False``."""
        git_bin = self.check_git_installed()
        cmd = [git_bin, *args]
        effective_timeout = self.timeout_seconds if timeout is None else timeout

        logger.debug("Executing Git command: %s", _redact_sensitive_text(" ".join(args)))
        try:
            result = subprocess.run(
                cmd,
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                check=False,
                timeout=effective_timeout,
            )
        except FileNotFoundError as exc:
            raise GitNotInstalledError("Git executable could not be launched.") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitTimeoutError(
                f"Git command 'git {' '.join(args[:2])}' timed out after {effective_timeout}s."
            ) from exc
        except PermissionError as exc:
            raise GitAutomationError(
                f"Permission denied while running Git in {self.repo_path}: {exc}"
            ) from exc

        if check and result.returncode != 0:
            raise _classify_git_error(args, result.stderr, result.stdout, result.returncode)
        return result

    # ------------------------------------------------------------------
    # Validation & Inspection
    # ------------------------------------------------------------------

    def validate_repository(self) -> Path:
        """Confirm ``self.repo_path`` is an existing Git work tree.

        Does NOT initialize a new repository.

        Raises:
            InvalidRepositoryError: If the path is missing or not a Git repo.
            GitNotInstalledError: If Git is not installed.
        """
        if not self.repo_path.is_dir():
            raise InvalidRepositoryError(
                f"Repository directory does not exist: {self.repo_path}"
            )

        result = self._run_git(
            ["rev-parse", "--is-inside-work-tree", "--show-toplevel"],
            check=False,
        )
        if result.returncode != 0:
            raise InvalidRepositoryError(
                f"Directory is not a valid Git repository: {self.repo_path}. "
                "Initialize it manually with 'git init -b main' if desired."
            )

        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines or lines[0].lower() != "true":
            raise InvalidRepositoryError(
                f"Directory is not inside a Git working tree: {self.repo_path}"
            )
        return Path(lines[1]).resolve() if len(lines) > 1 else self.repo_path

    def _get_remotes(self) -> list[str]:
        """Return configured Git remote names."""
        result = self._run_git(["remote"], check=False)
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def get_current_branch(self) -> str | None:
        """Return the current branch name, or ``None`` when in detached HEAD state."""
        self.validate_repository()
        result = self._run_git(["symbolic-ref", "--short", "-q", "HEAD"], check=False)
        if result.returncode != 0:
            return None
        name = result.stdout.strip()
        return name if name else None

    def get_repository_status(self) -> dict[str, Any]:
        """Return comprehensive, NUL-safe repository status information."""
        self.validate_repository()
        result = self._run_git(["status", "--porcelain=v2", "--branch", "-z"])
        status = _parse_porcelain_v2_z(result.stdout)
        remotes = self._get_remotes()
        status["repo_path"] = str(self.repo_path)
        status["remotes"] = remotes
        status["has_remote"] = bool(remotes)
        status["is_clean"] = not any(
            (
                status["staged"],
                status["modified"],
                status["added"],
                status["deleted"],
                status["untracked"],
                status["conflicts"],
            )
        )
        return status

    def get_changed_files(self) -> dict[str, list[str]]:
        """Return categorized lists of changed files in the repository."""
        status = self.get_repository_status()
        return {
            "staged": status["staged"],
            "modified": status["modified"],
            "added": status["added"],
            "deleted": status["deleted"],
            "untracked": status["untracked"],
            "conflicts": status["conflicts"],
        }

    # ------------------------------------------------------------------
    # Path Security & Selective Staging
    # ------------------------------------------------------------------

    def _resolve_repo_relative_path(self, raw_path: str | Path) -> str:
        """Validate that ``raw_path`` stays strictly inside ``self.repo_path``."""
        text = str(raw_path).strip()
        if not text:
            raise PathValidationError("File path cannot be empty.")
        if "\0" in text:
            raise PathValidationError("File path contains invalid null byte.")

        candidate = Path(text)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self.repo_path / candidate).resolve()

        try:
            rel_path = resolved.relative_to(self.repo_path)
        except ValueError as exc:
            raise PathValidationError(
                f"Path escapes repository boundary: {raw_path!r}."
            ) from exc

        rel_posix = rel_path.as_posix()
        if rel_posix in ("", "."):
            raise PathValidationError(
                "Staging the entire repository root is disallowed. Specify explicit files."
            )
        return rel_posix

    def _is_git_ignored(self, rel_posix: str) -> bool:
        """Return True if ``.gitignore`` rules exclude ``rel_posix``."""
        result = self._run_git(["check-ignore", "-q", "--", rel_posix], check=False)
        return result.returncode == 0

    def _is_tracked(self, rel_posix: str) -> bool:
        """Return True if ``rel_posix`` is currently tracked in the Git index."""
        result = self._run_git(["ls-files", "--error-unmatch", "--", rel_posix], check=False)
        return result.returncode == 0

    def stage_files(
        self,
        files: list[str | Path],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Selectively stage explicit file paths after safety and secret checks.

        Refuses empty file lists, directory-wide staging, paths outside the
        repository, sensitive files, and gitignored files.
        """
        self.validate_repository()
        if not files:
            raise PathValidationError(
                "At least one explicit file path must be provided for staging."
            )

        approved: list[str] = []
        seen: set[str] = set()

        for raw in files:
            rel_posix = self._resolve_repo_relative_path(raw)
            if rel_posix in seen:
                continue
            seen.add(rel_posix)

            if is_sensitive_path(rel_posix):
                raise SensitiveFileError(
                    f"Refusing to stage sensitive file: {rel_posix!r}."
                )

            abs_path = self.repo_path / rel_posix
            if abs_path.is_dir():
                raise PathValidationError(
                    f"Refusing to stage directory {rel_posix!r}; specify explicit file paths."
                )

            if not abs_path.exists() and not self._is_tracked(rel_posix):
                raise PathValidationError(
                    f"File does not exist and is not tracked: {rel_posix!r}."
                )

            if not self._is_tracked(rel_posix) and self._is_git_ignored(rel_posix):
                raise PathValidationError(
                    f"File is ignored by .gitignore and will not be staged: {rel_posix!r}."
                )

            approved.append(rel_posix)

        if not dry_run:
            self._run_git(["add", "--", *approved])
            logger.info("Staged %d file(s).", len(approved))

        return {
            "dry_run": dry_run,
            "files": approved,
        }

    def unstage_files(
        self,
        files: list[str | Path],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Unstage explicit file paths without modifying working tree files."""
        self.validate_repository()
        if not files:
            raise PathValidationError(
                "At least one explicit file path must be provided to unstage."
            )

        validated: list[str] = []
        seen: set[str] = set()
        for raw in files:
            rel_posix = self._resolve_repo_relative_path(raw)
            if rel_posix not in seen:
                seen.add(rel_posix)
                validated.append(rel_posix)

        if not dry_run:
            # Handle repositories with no initial commit yet cleanly.
            has_head = self._run_git(["rev-parse", "--verify", "HEAD"], check=False).returncode == 0
            if has_head:
                self._run_git(["reset", "HEAD", "--", *validated])
            else:
                self._run_git(["rm", "--cached", "--", *validated])
            logger.info("Unstaged %d file(s).", len(validated))

        return {
            "dry_run": dry_run,
            "files": validated,
        }

    # ------------------------------------------------------------------
    # Commit Generation & Execution
    # ------------------------------------------------------------------

    def generate_commit_message(self, staged_files: list[str] | None = None) -> str:
        """Generate a factual commit message derived strictly from staged files."""
        files = staged_files if staged_files is not None else self.get_changed_files()["staged"]
        if not files:
            raise EmptyCommitError(
                "Cannot generate a commit message because no files are staged."
            )

        daily_reports = [f for f in files if f.startswith("reports/daily/") and f.endswith(".md")]
        weekly_reports = [f for f in files if f.startswith("reports/weekly/") and f.endswith(".md")]
        has_log = "data/learning_log.json" in files

        if len(files) == len(daily_reports):
            if len(daily_reports) == 1:
                stem = Path(daily_reports[0]).stem
                return f"Update daily progress report ({stem})"
            return f"Update {len(daily_reports)} daily progress reports"

        if len(files) == len(weekly_reports):
            if len(weekly_reports) == 1:
                stem = Path(weekly_reports[0]).stem
                return f"Update weekly progress summary ({stem})"
            return f"Update {len(weekly_reports)} weekly progress summaries"

        if files == ["data/learning_log.json"]:
            return "Update learning progress log"

        parts: list[str] = []
        if has_log:
            parts.append("learning log")
        if daily_reports:
            parts.append(f"{len(daily_reports)} daily report(s)")
        if weekly_reports:
            parts.append(f"{len(weekly_reports)} weekly summary(ies)")
        other = [
            f
            for f in files
            if f != "data/learning_log.json" and f not in daily_reports and f not in weekly_reports
        ]
        if other:
            if len(other) <= 2:
                parts.append(", ".join(other))
            else:
                parts.append(f"{len(other)} project files")

        return f"Update {', '.join(parts)}"

    def commit_changes(
        self,
        message: str | None = None,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Commit currently staged changes after validation.

        Prevents empty commits and rejects blank commit messages.
        """
        self.validate_repository()
        staged_files = self.get_changed_files()["staged"]
        if not staged_files:
            raise EmptyCommitError(
                "No staged changes to commit. Stage specific files first."
            )

        if message is None:
            commit_msg = self.generate_commit_message(staged_files)
        else:
            if not isinstance(message, str) or not message.strip() or "\0" in message:
                raise ValueError("Commit message must be a non-empty string without null bytes.")
            commit_msg = message.strip()

        if dry_run:
            return {
                "dry_run": True,
                "message": commit_msg,
                "files": staged_files,
            }

        self._run_git(["commit", "-m", commit_msg])
        logger.info("Committed %d staged file(s).", len(staged_files))
        return {
            "dry_run": False,
            "message": commit_msg,
            "files": staged_files,
        }

    def get_recent_commits(self, limit: int = 10) -> list[dict[str, str]]:
        """Return up to ``limit`` recent commits from the current branch."""
        self.validate_repository()
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 100):
            raise ValueError("limit must be an integer between 1 and 100.")

        fmt = f"%H{_FIELD_SEP}%h{_FIELD_SEP}%an{_FIELD_SEP}%ad{_FIELD_SEP}%s"
        result = self._run_git(
            ["log", "-n", str(limit), f"--format={fmt}", "--date=iso-strict"],
            check=False,
        )
        if result.returncode != 0:
            lower = result.stderr.lower()
            if "does not have any commits yet" in lower or "bad default revision" in lower:
                return []
            raise _classify_git_error(["log"], result.stderr, result.stdout, result.returncode)

        commits: list[dict[str, str]] = []
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split(_FIELD_SEP, 4)
            if len(parts) == 5:
                commits.append(
                    {
                        "hash": parts[0],
                        "short_hash": parts[1],
                        "author": parts[2],
                        "date": parts[3],
                        "subject": parts[4],
                    }
                )
        return commits

    # ------------------------------------------------------------------
    # Remote Operations (Explicit Confirmation Required)
    # ------------------------------------------------------------------

    def _validate_remote_exists(self, remote_name: str) -> None:
        remotes = self._get_remotes()
        if remote_name not in remotes:
            raise RemoteError(
                f"Remote {remote_name!r} is not configured. "
                f"Configured remotes: {', '.join(remotes) if remotes else 'none'}."
            )

    def push_changes(
        self,
        *,
        remote: str | None = None,
        branch: str | None = None,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Push commits to a remote branch without force-pushing.

        Requires ``confirm=True`` unless ``dry_run=True``.
        """
        if not dry_run and not confirm:
            raise ConfirmationRequiredError(
                "Push requires explicit confirmation. Re-run with confirm=True or --confirm."
            )

        self.validate_repository()
        target_remote = parse_git_name(remote, default=self.default_remote, name="GIT_REMOTE")
        current_branch = self.get_current_branch()
        target_branch = parse_git_name(
            branch,
            default=current_branch or self.default_branch,
            name="GIT_BRANCH",
        )
        self._validate_remote_exists(target_remote)

        if dry_run:
            return {
                "dry_run": True,
                "remote": target_remote,
                "branch": target_branch,
                "command": f"git push {target_remote} {target_branch}",
            }

        self._run_git(["push", target_remote, target_branch], timeout=60)
        logger.info("Pushed to %s/%s.", target_remote, target_branch)
        return {
            "dry_run": False,
            "remote": target_remote,
            "branch": target_branch,
        }

    def pull_changes(
        self,
        *,
        remote: str | None = None,
        branch: str | None = None,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Pull fast-forward updates only after explicit confirmation.

        Refuses to run when tracked uncommitted changes exist so local work is
        never overwritten.
        """
        if not dry_run and not confirm:
            raise ConfirmationRequiredError(
                "Pull requires explicit confirmation. Re-run with confirm=True or --confirm."
            )

        self.validate_repository()
        target_remote = parse_git_name(remote, default=self.default_remote, name="GIT_REMOTE")
        current_branch = self.get_current_branch()
        target_branch = parse_git_name(
            branch,
            default=current_branch or self.default_branch,
            name="GIT_BRANCH",
        )
        self._validate_remote_exists(target_remote)

        status = self.get_repository_status()
        if status["conflicts"]:
            raise MergeConflictError(
                "Repository has unresolved merge conflicts. Resolve them manually before pulling."
            )
        if status["staged"] or status["modified"] or status["deleted"]:
            raise GitAutomationError(
                "Working tree has uncommitted tracked changes. Commit or stash them before pulling."
            )

        if dry_run:
            return {
                "dry_run": True,
                "remote": target_remote,
                "branch": target_branch,
                "command": f"git pull --ff-only {target_remote} {target_branch}",
            }

        self._run_git(["pull", "--ff-only", target_remote, target_branch], timeout=60)
        logger.info("Pulled fast-forward updates from %s/%s.", target_remote, target_branch)
        return {
            "dry_run": False,
            "remote": target_remote,
            "branch": target_branch,
        }


# ---------------------------------------------------------------------------
# CLI Interface
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for safe Git automation."""
    parser = argparse.ArgumentParser(
        prog="python -m automation.git_automation",
        description="Safe, selective Git automation without force-pushes or shell=True.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=BASE_DIR,
        help="Path to the target Git repository (defaults to project root).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("status", help="Show repository status summary.")
    subparsers.add_parser("branch", help="Show the current Git branch.")
    subparsers.add_parser("changed", help="List changed files grouped by status.")

    stage_parser = subparsers.add_parser("stage", help="Selectively stage explicit files.")
    stage_parser.add_argument("--files", nargs="+", required=True, help="Explicit file paths.")
    stage_parser.add_argument("--dry-run", action="store_true", help="Preview without staging.")

    unstage_parser = subparsers.add_parser("unstage", help="Unstage explicit files.")
    unstage_parser.add_argument("--files", nargs="+", required=True, help="Explicit file paths.")
    unstage_parser.add_argument("--dry-run", action="store_true", help="Preview without unstaging.")

    commit_parser = subparsers.add_parser("commit", help="Commit staged changes.")
    commit_parser.add_argument("--message", help="Explicit commit message.")
    commit_parser.add_argument("--dry-run", action="store_true", help="Preview without committing.")

    log_parser = subparsers.add_parser("log", help="Show recent commits.")
    log_parser.add_argument("--limit", type=int, default=10, help="Number of commits (1-100).")

    push_parser = subparsers.add_parser("push", help="Push commits (requires --confirm).")
    push_parser.add_argument("--remote", help="Remote name.")
    push_parser.add_argument("--branch", help="Branch name.")
    push_parser.add_argument("--confirm", action="store_true", help="Authorize the push.")
    push_parser.add_argument("--dry-run", action="store_true", help="Preview push command.")

    pull_parser = subparsers.add_parser("pull", help="Fast-forward pull (requires --confirm).")
    pull_parser.add_argument("--remote", help="Remote name.")
    pull_parser.add_argument("--branch", help="Branch name.")
    pull_parser.add_argument("--confirm", action="store_true", help="Authorize the pull.")
    pull_parser.add_argument("--dry-run", action="store_true", help="Preview pull command.")

    return parser


def _print_status(status: dict[str, Any]) -> None:
    branch_label = "DETACHED HEAD" if status["is_detached"] else (status["branch"] or "Unknown")
    print(f"Repository: {status['repo_path']}")
    print(f"Branch:     {branch_label}")
    if status["upstream"]:
        print(
            f"Upstream:   {status['upstream']} "
            f"(ahead {status['ahead']}, behind {status['behind']})"
        )
    print(f"Remotes:    {', '.join(status['remotes']) if status['remotes'] else 'None'}")
    print(f"Clean:      {status['is_clean']}")

    for key, label in (
        ("conflicts", "Conflicts"),
        ("staged", "Staged"),
        ("modified", "Modified"),
        ("added", "Added"),
        ("deleted", "Deleted"),
        ("untracked", "Untracked"),
    ):
        items = status[key]
        if items:
            print(f"\n{label} ({len(items)}):")
            for item in items:
                print(f"  - {item}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for safe Git operations."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        settings = load_config()
        configure_logging(
            level=settings.log_level,
            log_file=None,
            secret_values=(settings.github_token,) if settings.github_token else (),
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    git = GitAutomation(repo_path=args.repo)

    try:
        if args.command == "status":
            _print_status(git.get_repository_status())
            return 0

        if args.command == "branch":
            branch = git.get_current_branch()
            print("DETACHED HEAD" if branch is None else branch)
            return 0

        if args.command == "changed":
            changed = git.get_changed_files()
            for bucket, items in changed.items():
                print(f"{bucket}: {', '.join(items) if items else 'none'}")
            return 0

        if args.command == "stage":
            result = git.stage_files(args.files, dry_run=args.dry_run)
            verb = "Would stage" if result["dry_run"] else "Staged"
            print(f"{verb} {len(result['files'])} file(s): {', '.join(result['files'])}")
            return 0

        if args.command == "unstage":
            result = git.unstage_files(args.files, dry_run=args.dry_run)
            verb = "Would unstage" if result["dry_run"] else "Unstaged"
            print(f"{verb} {len(result['files'])} file(s): {', '.join(result['files'])}")
            return 0

        if args.command == "commit":
            result = git.commit_changes(message=args.message, dry_run=args.dry_run)
            verb = "Would commit" if result["dry_run"] else "Committed"
            print(f"{verb}: {result['message']}")
            print(f"Files ({len(result['files'])}): {', '.join(result['files'])}")
            return 0

        if args.command == "log":
            commits = git.get_recent_commits(limit=args.limit)
            if not commits:
                print("No commits found.")
                return 0
            for item in commits:
                print(f"{item['short_hash']} | {item['date']} | {item['author']} | {item['subject']}")
            return 0

        if args.command == "push":
            result = git.push_changes(
                remote=args.remote,
                branch=args.branch,
                confirm=args.confirm,
                dry_run=args.dry_run,
            )
            if result["dry_run"]:
                print(f"Dry run: would execute '{result['command']}'")
            else:
                print(f"Pushed to {result['remote']}/{result['branch']}.")
            return 0

        if args.command == "pull":
            result = git.pull_changes(
                remote=args.remote,
                branch=args.branch,
                confirm=args.confirm,
                dry_run=args.dry_run,
            )
            if result["dry_run"]:
                print(f"Dry run: would execute '{result['command']}'")
            else:
                print(f"Pulled fast-forward updates from {result['remote']}/{result['branch']}.")
            return 0

        parser.error(f"Unknown command: {args.command}")
    except (GitAutomationError, ValueError, ConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
