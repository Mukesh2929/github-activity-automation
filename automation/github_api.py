"""Read-only, secure GitHub REST API client.

Provides the :class:`GitHubAPI` class for validating tokens, retrieving
authenticated user details, repository metadata, commits, branches, workflow
runs, and rate-limit status via HTTPS using ``Authorization: Bearer <token>``.

No write operations (POST/PUT/PATCH/DELETE) exist in this module.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Final
from urllib.parse import urlparse

import requests

from automation import __version__
from config import (
    ConfigError,
    Settings,
    configure_logging,
    load_config,
    parse_repository,
)

logger = logging.getLogger("github_activity_automation.github_api")

# ---------------------------------------------------------------------------
# API Constants
# ---------------------------------------------------------------------------

GITHUB_API_BASE_URL: Final[str] = "https://api.github.com"
GITHUB_API_HOST: Final[str] = "api.github.com"
GITHUB_API_VERSION: Final[str] = "2022-11-28"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 15.0
DEFAULT_PER_PAGE: Final[int] = 30
DEFAULT_MAX_PAGES: Final[int] = 10
USER_AGENT: Final[str] = f"github-activity-automation/{__version__}"

_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"
)
_BEARER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(Bearer\s+)\S+", re.IGNORECASE
)
_SHA_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{7,40}$")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class GitHubAPIError(Exception):
    """Base exception for GitHub REST API errors."""


class GitHubAuthenticationError(GitHubAPIError):
    """Raised when the token is missing, invalid, or rejected (HTTP 401)."""


class GitHubPermissionError(GitHubAPIError):
    """Raised when the token lacks sufficient permissions (HTTP 403)."""


class GitHubNotFoundError(GitHubAPIError):
    """Raised when the requested GitHub resource is not found (HTTP 404)."""


class GitHubRateLimitError(GitHubAPIError):
    """Raised when GitHub API rate limits are exceeded (HTTP 403/429)."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: int | None = None,
        reset_at: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.reset_at = reset_at


class GitHubNetworkError(GitHubAPIError):
    """Raised on connection or transport-level errors."""


class GitHubTimeoutError(GitHubAPIError):
    """Raised when an API request exceeds its configured timeout."""


class GitHubValidationError(GitHubAPIError, ValueError):
    """Raised when repository names, SHAs, or pagination inputs are invalid."""


# ---------------------------------------------------------------------------
# Security & Parsing Helpers
# ---------------------------------------------------------------------------


def _redact(text: str, token: str | None = None) -> str:
    """Redact tokens and Bearer credentials from logs and exception messages."""
    sanitized = text
    if token:
        sanitized = sanitized.replace(token, "[REDACTED_TOKEN]")
    sanitized = _TOKEN_PATTERN.sub("[REDACTED_TOKEN]", sanitized)
    sanitized = _BEARER_PATTERN.sub(r"\1[REDACTED_TOKEN]", sanitized)
    return sanitized


def _parse_int_header(headers: Any, name: str) -> int | None:
    """Safely parse an integer HTTP header value."""
    raw = headers.get(name) if headers is not None else None
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (ValueError, TypeError):
        return None


def _extract_rate_limit_headers(headers: Any) -> dict[str, int | None]:
    """Extract GitHub rate-limit headers from an HTTP response."""
    return {
        "limit": _parse_int_header(headers, "X-RateLimit-Limit"),
        "remaining": _parse_int_header(headers, "X-RateLimit-Remaining"),
        "used": _parse_int_header(headers, "X-RateLimit-Used"),
        "reset": _parse_int_header(headers, "X-RateLimit-Reset"),
    }


def _extract_api_message(response: requests.Response, token: str | None) -> str:
    """Safely extract GitHub's JSON ``message`` field or fallback status text."""
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("message"):
            return _redact(str(payload["message"]), token)
    except ValueError:
        pass
    reason = getattr(response, "reason", None) or "Unexpected API response"
    return _redact(str(reason), token)


def _is_safe_github_url(url: str) -> bool:
    """Ensure pagination links stay on HTTPS ``api.github.com``."""
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.netloc.lower() == GITHUB_API_HOST


def _format_reset_utc(reset_epoch: int | None) -> str | None:
    """Convert a Unix epoch reset timestamp into an ISO 8601 UTC string."""
    if reset_epoch is None:
        return None
    try:
        return datetime.fromtimestamp(reset_epoch, tz=timezone.utc).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


# ---------------------------------------------------------------------------
# GitHubAPI Client (Read-Only)
# ---------------------------------------------------------------------------


class GitHubAPI:
    """Read-only client for the GitHub REST API v3.

    Args:
        token: Optional GitHub token. Defaults to ``GITHUB_TOKEN`` from :mod:`config`.
        repository: Optional ``owner/repo`` string. Defaults to ``GITHUB_REPOSITORY``
            from :mod:`config`.
        timeout_seconds: HTTP request timeout in seconds.
        session: Optional pre-configured ``requests.Session`` (useful for testing).
        settings: Optional pre-loaded :class:`Settings` instance.
    """

    def __init__(
        self,
        token: str | None = None,
        repository: str | None = None,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        session: requests.Session | None = None,
        settings: Settings | None = None,
    ) -> None:
        cfg = settings if settings is not None else self._safe_load_config()

        raw_token = token if token is not None else (cfg.github_token if cfg else None)
        cleaned_token = raw_token.strip() if isinstance(raw_token, str) and raw_token.strip() else None
        self._token: str | None = cleaned_token

        raw_repo = repository if repository is not None else (cfg.github_repository if cfg else None)
        try:
            self.repository: str | None = parse_repository(raw_repo)
        except ConfigError as exc:
            raise GitHubValidationError(str(exc)) from exc

        if timeout_seconds <= 0:
            raise GitHubValidationError("timeout_seconds must be greater than zero.")
        self.timeout_seconds = timeout_seconds
        self._session = session if session is not None else requests.Session()
        self._owns_session = session is None
        self.last_rate_limit: dict[str, int | None] = {
            "limit": None,
            "remaining": None,
            "used": None,
            "reset": None,
        }

    def __repr__(self) -> str:
        """Never expose the authentication token in repr output."""
        token_state = "[CONFIGURED]" if self._token else None
        return (
            f"GitHubAPI(repository={self.repository!r}, "
            f"token={token_state!r}, timeout_seconds={self.timeout_seconds!r})"
        )

    def __enter__(self) -> GitHubAPI:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP session if owned by this instance."""
        if self._owns_session:
            self._session.close()

    @staticmethod
    def _safe_load_config() -> Settings | None:
        try:
            return load_config()
        except ConfigError:
            return None

    def _require_token(self) -> str:
        if not self._token:
            raise GitHubAuthenticationError(
                "GitHub token is missing. Set GITHUB_TOKEN in your environment or local .env file."
            )
        return self._token

    def _require_repository(self, repository: str | None = None) -> tuple[str, str]:
        target = repository if repository is not None else self.repository
        if not target:
            raise GitHubValidationError(
                "GitHub repository is not configured. Set GITHUB_REPOSITORY (owner/repo) "
                "or pass --repo owner/repo."
            )
        try:
            validated = parse_repository(target)
        except ConfigError as exc:
            raise GitHubValidationError(str(exc)) from exc
        if validated is None:
            raise GitHubValidationError("GitHub repository cannot be empty.")
        owner, name = validated.split("/", 1)
        return owner, name

    def _build_headers(self, *, require_auth: bool = True) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if require_auth:
            headers["Authorization"] = f"Bearer {self._require_token()}"
        elif self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _request_get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        require_auth: bool = True,
    ) -> requests.Response:
        """Execute a single read-only HTTPS GET request with full error handling."""
        if not _is_safe_github_url(url):
            raise GitHubValidationError(
                f"Refusing request to untrusted or non-HTTPS URL: {_redact(url, self._token)}"
            )

        headers = self._build_headers(require_auth=require_auth)
        try:
            response = self._session.get(
                url,
                headers=headers,
                params=params,
                timeout=self.timeout_seconds,
            )
        except requests.Timeout as exc:
            raise GitHubTimeoutError(
                f"GitHub API request timed out after {self.timeout_seconds}s."
            ) from exc
        except requests.ConnectionError as exc:
            raise GitHubNetworkError(
                f"Network error while connecting to GitHub API: {_redact(str(exc), self._token)}"
            ) from exc
        except requests.RequestException as exc:
            raise GitHubNetworkError(
                f"Unexpected HTTP client error: {_redact(str(exc), self._token)}"
            ) from exc

        self.last_rate_limit = _extract_rate_limit_headers(response.headers)
        self._raise_for_status(response)
        return response

    def _raise_for_status(self, response: requests.Response) -> None:
        status = response.status_code
        if 200 <= status < 300:
            return

        message = _extract_api_message(response, self._token)
        retry_after = _parse_int_header(response.headers, "Retry-After")
        reset_at = self.last_rate_limit.get("reset")
        remaining = self.last_rate_limit.get("remaining")

        if status == 401:
            raise GitHubAuthenticationError(
                f"GitHub authentication failed (HTTP 401): {message}"
            )

        if status == 429 or (
            status == 403 and (remaining == 0 or "rate limit" in message.lower())
        ):
            hint_parts: list[str] = []
            if retry_after is not None:
                hint_parts.append(f"Retry after {retry_after}s.")
            reset_iso = _format_reset_utc(reset_at)
            if reset_iso:
                hint_parts.append(f"Resets at {reset_iso}.")
            hint = f" {' '.join(hint_parts)}" if hint_parts else ""
            raise GitHubRateLimitError(
                f"GitHub API rate limit exceeded (HTTP {status}): {message}.{hint}",
                retry_after=retry_after,
                reset_at=reset_at,
            )

        if status == 403:
            raise GitHubPermissionError(
                f"Insufficient GitHub permissions (HTTP 403): {message}"
            )

        if status == 404:
            raise GitHubNotFoundError(
                f"GitHub resource not found (HTTP 404): {message}"
            )

        raise GitHubAPIError(
            f"GitHub API request failed (HTTP {status}): {message}"
        )

    def _parse_json(self, response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise GitHubAPIError(
                f"GitHub API returned invalid JSON: {_redact(str(exc), self._token)}"
            ) from exc

    def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        require_auth: bool = True,
    ) -> Any:
        url = f"{GITHUB_API_BASE_URL}/{path.lstrip('/')}"
        response = self._request_get(url, params=params, require_auth=require_auth)
        return self._parse_json(response)

    def _get_paginated(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        limit: int | None = None,
        per_page: int = DEFAULT_PER_PAGE,
        max_pages: int = DEFAULT_MAX_PAGES,
        items_key: str | None = None,
        require_auth: bool = True,
    ) -> list[dict[str, Any]]:
        """Safely fetch paginated list endpoints with strict page and item bounds."""
        if isinstance(per_page, bool) or not (1 <= per_page <= 100):
            raise GitHubValidationError("per_page must be an integer between 1 and 100.")
        if isinstance(max_pages, bool) or not (1 <= max_pages <= 20):
            raise GitHubValidationError("max_pages must be an integer between 1 and 20.")
        if limit is not None and (isinstance(limit, bool) or not (1 <= limit <= 1000)):
            raise GitHubValidationError("limit must be an integer between 1 and 1000.")

        effective_per_page = min(per_page, limit) if limit is not None else per_page
        query: dict[str, Any] = dict(params or {})
        query["per_page"] = effective_per_page

        collected: list[dict[str, Any]] = []
        next_url: str | None = f"{GITHUB_API_BASE_URL}/{path.lstrip('/')}"
        next_params: dict[str, Any] | None = query

        for _page in range(max_pages):
            if not next_url:
                break
            response = self._request_get(next_url, params=next_params, require_auth=require_auth)
            payload = self._parse_json(response)

            if items_key is not None:
                if not isinstance(payload, dict) or not isinstance(payload.get(items_key), list):
                    raise GitHubAPIError(
                        f"Unexpected paginated API response: expected list at '{items_key}'."
                    )
                page_items = payload[items_key]
            else:
                if not isinstance(payload, list):
                    raise GitHubAPIError(
                        "Unexpected paginated API response: expected a JSON list."
                    )
                page_items = payload

            if not page_items:
                break

            for item in page_items:
                if isinstance(item, dict):
                    collected.append(item)
                    if limit is not None and len(collected) >= limit:
                        return collected

            next_link = response.links.get("next", {}) if getattr(response, "links", None) else {}
            candidate_url = next_link.get("url") if isinstance(next_link, dict) else None
            if candidate_url and _is_safe_github_url(candidate_url):
                next_url = candidate_url
                next_params = None  # GitHub's next link already includes query params
            else:
                break

        return collected

    # ------------------------------------------------------------------
    # Public Read-Only Methods
    # ------------------------------------------------------------------

    def validate_token(self) -> dict[str, Any]:
        """Verify the configured token by calling ``GET /user``."""
        user = self.get_authenticated_user()
        return {
            "valid": True,
            "login": user["login"],
            "name": user["name"],
            "rate_limit_remaining": self.last_rate_limit.get("remaining"),
        }

    def get_authenticated_user(self) -> dict[str, Any]:
        """Retrieve profile details for the authenticated GitHub user."""
        data = self._get_json("/user", require_auth=True)
        if not isinstance(data, dict) or "login" not in data:
            raise GitHubAPIError("Unexpected response format from /user endpoint.")
        return {
            "login": data.get("login"),
            "name": data.get("name"),
            "id": data.get("id"),
            "html_url": data.get("html_url"),
            "public_repos": data.get("public_repos"),
            "followers": data.get("followers"),
            "following": data.get("following"),
        }

    def get_repository_info(self, repository: str | None = None) -> dict[str, Any]:
        """Retrieve metadata for the configured (or specified) repository."""
        owner, name = self._require_repository(repository)
        data = self._get_json(f"/repos/{owner}/{name}", require_auth=True)
        if not isinstance(data, dict) or "full_name" not in data:
            raise GitHubAPIError("Unexpected response format from repository endpoint.")

        owner_obj = data.get("owner") if isinstance(data.get("owner"), dict) else {}
        visibility = data.get("visibility")
        if visibility is None and isinstance(data.get("private"), bool):
            visibility = "private" if data["private"] else "public"

        return {
            "name": data.get("name"),
            "full_name": data.get("full_name"),
            "owner": owner_obj.get("login"),
            "description": data.get("description"),
            "default_branch": data.get("default_branch"),
            "visibility": visibility,
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "stars": data.get("stargazers_count"),
            "forks": data.get("forks_count"),
            "open_issues": data.get("open_issues_count"),
            "html_url": data.get("html_url"),
        }

    def get_repository_commits(
        self,
        *,
        repository: str | None = None,
        branch: str | None = None,
        limit: int = 10,
        per_page: int = DEFAULT_PER_PAGE,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> list[dict[str, Any]]:
        """Retrieve commits for the repository with safe pagination."""
        owner, name = self._require_repository(repository)
        params: dict[str, Any] = {}
        if branch:
            params["sha"] = branch

        raw_commits = self._get_paginated(
            f"/repos/{owner}/{name}/commits",
            params=params,
            limit=limit,
            per_page=per_page,
            max_pages=max_pages,
            require_auth=True,
        )

        commits: list[dict[str, Any]] = []
        for item in raw_commits:
            sha = str(item.get("sha", ""))
            commit_obj = item.get("commit") if isinstance(item.get("commit"), dict) else {}
            author_obj = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
            gh_author = item.get("author") if isinstance(item.get("author"), dict) else {}
            author_name = author_obj.get("name") or gh_author.get("login")
            message = str(commit_obj.get("message", "")).splitlines()[0] if commit_obj.get("message") else ""

            commits.append(
                {
                    "sha": sha,
                    "short_sha": sha[:7] if sha else "",
                    "message": message,
                    "author": author_name,
                    "date": author_obj.get("date"),
                    "html_url": item.get("html_url"),
                }
            )
        return commits

    def get_commit_details(
        self,
        sha: str,
        *,
        repository: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve detailed metadata and file stats for a single commit SHA."""
        if not isinstance(sha, str) or not _SHA_PATTERN.fullmatch(sha.strip()):
            raise GitHubValidationError(
                f"Invalid commit SHA: {sha!r}. Expected 7-40 hexadecimal characters."
            )
        owner, name = self._require_repository(repository)
        data = self._get_json(f"/repos/{owner}/{name}/commits/{sha.strip()}", require_auth=True)
        if not isinstance(data, dict) or "sha" not in data:
            raise GitHubAPIError("Unexpected response format from commit details endpoint.")

        commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
        author_obj = commit_obj.get("author") if isinstance(commit_obj.get("author"), dict) else {}
        stats_obj = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        files_raw = data.get("files") if isinstance(data.get("files"), list) else []

        return {
            "sha": data["sha"],
            "short_sha": str(data["sha"])[:7],
            "message": commit_obj.get("message"),
            "author": author_obj.get("name"),
            "date": author_obj.get("date"),
            "html_url": data.get("html_url"),
            "stats": {
                "additions": stats_obj.get("additions", 0),
                "deletions": stats_obj.get("deletions", 0),
                "total": stats_obj.get("total", 0),
            },
            "files": [
                {
                    "filename": item.get("filename"),
                    "status": item.get("status"),
                    "changes": item.get("changes", 0),
                }
                for item in files_raw
                if isinstance(item, dict)
            ],
        }

    def get_repository_branches(
        self,
        *,
        repository: str | None = None,
        per_page: int = DEFAULT_PER_PAGE,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> list[dict[str, Any]]:
        """Retrieve branches with default-branch identification and protection status."""
        owner, name = self._require_repository(repository)
        repo_info = self.get_repository_info(f"{owner}/{name}")
        default_branch = repo_info.get("default_branch")

        raw_branches = self._get_paginated(
            f"/repos/{owner}/{name}/branches",
            per_page=per_page,
            max_pages=max_pages,
            require_auth=True,
        )

        branches: list[dict[str, Any]] = []
        for item in raw_branches:
            branch_name = item.get("name")
            commit_obj = item.get("commit") if isinstance(item.get("commit"), dict) else {}
            branches.append(
                {
                    "name": branch_name,
                    "is_default": bool(default_branch and branch_name == default_branch),
                    "latest_commit_sha": commit_obj.get("sha"),
                    "protected": item.get("protected"),
                }
            )
        return branches

    def get_rate_limit(self) -> dict[str, Any]:
        """Retrieve current GitHub REST API core rate-limit status."""
        data = self._get_json("/rate_limit", require_auth=True)
        if not isinstance(data, dict):
            raise GitHubAPIError("Unexpected response format from /rate_limit endpoint.")

        resources = data.get("resources") if isinstance(data.get("resources"), dict) else {}
        core = resources.get("core") if isinstance(resources.get("core"), dict) else data.get("rate", {})
        if not isinstance(core, dict):
            core = {}

        reset_epoch = core.get("reset")
        return {
            "limit": core.get("limit"),
            "remaining": core.get("remaining"),
            "used": core.get("used"),
            "reset": reset_epoch,
            "reset_utc": _format_reset_utc(reset_epoch if isinstance(reset_epoch, int) else None),
        }

    def get_workflow_runs(
        self,
        *,
        repository: str | None = None,
        branch: str | None = None,
        status: str | None = None,
        limit: int = 10,
        per_page: int = DEFAULT_PER_PAGE,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        """Retrieve recent GitHub Actions workflow runs (read-only)."""
        owner, name = self._require_repository(repository)
        params: dict[str, Any] = {}
        if branch:
            params["branch"] = branch
        if status:
            params["status"] = status

        raw_runs = self._get_paginated(
            f"/repos/{owner}/{name}/actions/runs",
            params=params,
            limit=limit,
            per_page=per_page,
            max_pages=max_pages,
            items_key="workflow_runs",
            require_auth=True,
        )

        runs: list[dict[str, Any]] = []
        for item in raw_runs:
            runs.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "status": item.get("status"),
                    "conclusion": item.get("conclusion"),
                    "branch": item.get("head_branch"),
                    "event": item.get("event"),
                    "created_at": item.get("created_at"),
                    "html_url": item.get("html_url"),
                }
            )
        return runs


# ---------------------------------------------------------------------------
# CLI Interface
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for read-only GitHub API queries."""
    parser = argparse.ArgumentParser(
        prog="python -m automation.github_api",
        description="Read-only GitHub REST API client (never exposes tokens).",
    )
    parser.add_argument(
        "--repo",
        help="Optional repository override in owner/repo format.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("validate-token", help="Verify configured GITHUB_TOKEN.")
    subparsers.add_parser("user", help="Show authenticated user profile.")
    subparsers.add_parser("repo", help="Show configured repository metadata.")

    commits_parser = subparsers.add_parser("commits", help="List recent repository commits.")
    commits_parser.add_argument("--limit", type=int, default=10, help="Maximum commits (1-1000).")
    commits_parser.add_argument("--branch", help="Optional branch or ref name.")

    commit_parser = subparsers.add_parser("commit", help="Show details for a single commit SHA.")
    commit_parser.add_argument("sha", help="Commit SHA (7-40 hex chars).")

    subparsers.add_parser("branches", help="List repository branches.")
    subparsers.add_parser("rate-limit", help="Show current API rate-limit status.")

    wf_parser = subparsers.add_parser("workflows", help="List recent GitHub Actions workflow runs.")
    wf_parser.add_argument("--limit", type=int, default=10, help="Maximum runs (1-1000).")
    wf_parser.add_argument("--branch", help="Optional branch filter.")
    wf_parser.add_argument("--status", help="Optional status filter.")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for read-only GitHub API inspection."""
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

    try:
        with GitHubAPI(repository=args.repo, settings=settings) as api:
            if args.command == "validate-token":
                result = api.validate_token()
                print(
                    f"Token valid for user: {result['login']} "
                    f"(remaining quota: {result['rate_limit_remaining']})"
                )
                return 0

            if args.command == "user":
                user = api.get_authenticated_user()
                print(f"Login:        {user['login']}")
                print(f"Name:         {user['name'] or '-'}")
                print(f"Public Repos: {user['public_repos']}")
                print(f"Followers:    {user['followers']}")
                print(f"URL:          {user['html_url']}")
                return 0

            if args.command == "repo":
                repo = api.get_repository_info()
                print(f"Repository:     {repo['full_name']}")
                print(f"Owner:          {repo['owner']}")
                print(f"Description:    {repo['description'] or '-'}")
                print(f"Default Branch: {repo['default_branch']}")
                print(f"Visibility:     {repo['visibility']}")
                print(f"Stars:          {repo['stars']}")
                print(f"Forks:          {repo['forks']}")
                print(f"Open Issues:    {repo['open_issues']}")
                print(f"Created:        {repo['created_at']}")
                print(f"Updated:        {repo['updated_at']}")
                print(f"URL:            {repo['html_url']}")
                return 0

            if args.command == "commits":
                commits = api.get_repository_commits(limit=args.limit, branch=args.branch)
                if not commits:
                    print("No commits found.")
                    return 0
                for item in commits:
                    print(
                        f"{item['short_sha']} | {item['date']} | "
                        f"{item['author']} | {item['message']}"
                    )
                return 0

            if args.command == "commit":
                detail = api.get_commit_details(args.sha)
                print(f"SHA:      {detail['sha']}")
                print(f"Author:   {detail['author']}")
                print(f"Date:     {detail['date']}")
                print(f"Message:  {detail['message']}")
                print(
                    f"Changes:  +{detail['stats']['additions']} / "
                    f"-{detail['stats']['deletions']} ({len(detail['files'])} files)"
                )
                print(f"URL:      {detail['html_url']}")
                return 0

            if args.command == "branches":
                branches = api.get_repository_branches()
                if not branches:
                    print("No branches found.")
                    return 0
                for branch in branches:
                    default_tag = " (default)" if branch["is_default"] else ""
                    prot_tag = " [protected]" if branch["protected"] else ""
                    sha_short = (branch["latest_commit_sha"] or "")[:7]
                    print(f"- {branch['name']}{default_tag}{prot_tag} @ {sha_short}")
                return 0

            if args.command == "rate-limit":
                rl = api.get_rate_limit()
                print(f"Limit:     {rl['limit']}")
                print(f"Remaining: {rl['remaining']}")
                print(f"Used:      {rl['used']}")
                print(f"Reset UTC: {rl['reset_utc'] or '-'}")
                return 0

            if args.command == "workflows":
                runs = api.get_workflow_runs(
                    limit=args.limit,
                    branch=args.branch,
                    status=args.status,
                )
                if not runs:
                    print("No workflow runs found.")
                    return 0
                for run in runs:
                    print(
                        f"#{run['id']} | {run['name']} | {run['status']} "
                        f"({run['conclusion'] or '-'}) | {run['branch']} | {run['created_at']}"
                    )
                return 0

            parser.error(f"Unknown command: {args.command}")
    except (GitHubAPIError, ConfigError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
