"""Unit tests for Phase 7 read-only GitHubAPI client using mocked HTTP responses."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from automation.github_api import (
    GITHUB_API_VERSION,
    GitHubAPI,
    GitHubAPIError,
    GitHubAuthenticationError,
    GitHubNetworkError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubTimeoutError,
    GitHubValidationError,
    main,
)
from config import Settings

FAKE_TOKEN = "ghp_UnitTestOnlyPlaceholderToken1234567890"


def _mock_response(
    status_code: int = 200,
    json_data: Any = None,
    *,
    headers: dict[str, str] | None = None,
    links: dict[str, dict[str, str]] | None = None,
    json_error: bool = False,
    reason: str = "OK",
) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.reason = reason
    resp.headers = headers or {
        "X-RateLimit-Limit": "5000",
        "X-RateLimit-Remaining": "4999",
        "X-RateLimit-Used": "1",
        "X-RateLimit-Reset": "1767225600",
    }
    resp.links = links or {}
    if json_error:
        resp.json.side_effect = ValueError("Invalid JSON")
    else:
        resp.json.return_value = json_data
    return resp


def _make_api(session: MagicMock, token: str | None = FAKE_TOKEN, repo: str | None = "octocat/demo") -> GitHubAPI:
    return GitHubAPI(token=token, repository=repo, session=session)


def test_validate_token_and_authenticated_user_with_secure_headers() -> None:
    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(
        json_data={
            "login": "octocat",
            "name": "The Octocat",
            "id": 1,
            "html_url": "https://github.com/octocat",
            "public_repos": 8,
            "followers": 100,
            "following": 5,
        }
    )

    api = _make_api(session)
    assert FAKE_TOKEN not in repr(api)

    result = api.validate_token()
    assert result["valid"] is True
    assert result["login"] == "octocat"
    assert result["rate_limit_remaining"] == 4999

    call_kwargs = session.get.call_args.kwargs
    headers = call_kwargs["headers"]
    assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
    assert headers["X-GitHub-Api-Version"] == GITHUB_API_VERSION
    assert headers["Accept"] == "application/vnd.github+json"
    assert "github-activity-automation/" in headers["User-Agent"]
    assert call_kwargs["timeout"] > 0
    assert FAKE_TOKEN not in session.get.call_args.args[0]


def test_missing_and_invalid_token_handling() -> None:
    session = MagicMock(spec=requests.Session)
    api_no_token = _make_api(session, token=None)

    with pytest.raises(GitHubAuthenticationError, match="missing"):
        api_no_token.get_authenticated_user()
    session.get.assert_not_called()

    session.get.return_value = _mock_response(
        status_code=401,
        json_data={"message": f"Bad credentials for {FAKE_TOKEN}"},
        reason="Unauthorized",
    )
    api_bad = _make_api(session, token=FAKE_TOKEN)
    with pytest.raises(GitHubAuthenticationError) as exc_info:
        api_bad.get_authenticated_user()
    assert FAKE_TOKEN not in str(exc_info.value)
    assert "[REDACTED_TOKEN]" in str(exc_info.value)


def test_repository_info_and_not_found() -> None:
    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(
        json_data={
            "name": "github-activity-automation",
            "full_name": "octocat/github-activity-automation",
            "owner": {"login": "octocat"},
            "description": "Automated progress reporting",
            "default_branch": "main",
            "visibility": "public",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-12-27T00:00:00Z",
            "stargazers_count": 12,
            "forks_count": 3,
            "open_issues_count": 1,
            "html_url": "https://github.com/octocat/github-activity-automation",
        }
    )

    api = _make_api(session)
    info = api.get_repository_info()
    assert info["full_name"] == "octocat/github-activity-automation"
    assert info["owner"] == "octocat"
    assert info["stars"] == 12
    assert info["forks"] == 3
    assert info["visibility"] == "public"

    session.get.return_value = _mock_response(
        status_code=404,
        json_data={"message": "Not Found"},
        reason="Not Found",
    )
    with pytest.raises(GitHubNotFoundError, match="404"):
        api.get_repository_info()


def test_commits_pagination_and_max_pages_limit() -> None:
    session = MagicMock(spec=requests.Session)
    page1 = _mock_response(
        json_data=[
            {
                "sha": "1111111abcdef1234567890",
                "commit": {"message": "First commit\n\nDetails", "author": {"name": "Dev", "date": "2026-12-27T10:00:00Z"}},
                "html_url": "https://github.com/octocat/demo/commit/1111111",
            },
            {
                "sha": "2222222abcdef1234567890",
                "commit": {"message": "Second commit", "author": {"name": "Dev", "date": "2026-12-26T10:00:00Z"}},
                "html_url": "https://github.com/octocat/demo/commit/2222222",
            },
        ],
        links={"next": {"url": "https://api.github.com/repos/octocat/demo/commits?page=2"}},
    )
    page2 = _mock_response(
        json_data=[
            {
                "sha": "3333333abcdef1234567890",
                "commit": {"message": "Third commit", "author": {"name": "Dev", "date": "2026-12-25T10:00:00Z"}},
                "html_url": "https://github.com/octocat/demo/commit/3333333",
            }
        ],
        links={"next": {"url": "https://evil.example.com/steal-token"}},  # Must be ignored!
    )
    session.get.side_effect = [page1, page2]

    api = _make_api(session)
    commits = api.get_repository_commits(limit=10, per_page=2, max_pages=3)
    assert len(commits) == 3
    assert commits[0]["short_sha"] == "1111111"
    assert commits[0]["message"] == "First commit"
    assert session.get.call_count == 2  # Evil off-origin link was never followed!

    # Validate max_pages cap
    with pytest.raises(GitHubValidationError, match="max_pages"):
        api.get_repository_commits(max_pages=99)


def test_commit_details_and_sha_validation() -> None:
    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(
        json_data={
            "sha": "abcdef1234567890",
            "commit": {"message": "Add module", "author": {"name": "Dev", "date": "2026-12-27T10:00:00Z"}},
            "html_url": "https://github.com/octocat/demo/commit/abcdef1",
            "stats": {"additions": 40, "deletions": 5, "total": 45},
            "files": [{"filename": "config.py", "status": "modified", "changes": 45}],
        }
    )

    api = _make_api(session)
    detail = api.get_commit_details("abcdef1")
    assert detail["stats"]["additions"] == 40
    assert detail["files"][0]["filename"] == "config.py"

    with pytest.raises(GitHubValidationError, match="Invalid commit SHA"):
        api.get_commit_details("not-a-sha!")


def test_branches_retrieval() -> None:
    session = MagicMock(spec=requests.Session)
    session.get.side_effect = [
        _mock_response(json_data={"full_name": "octocat/demo", "default_branch": "main"}),
        _mock_response(
            json_data=[
                {"name": "main", "commit": {"sha": "aaaa111"}, "protected": True},
                {"name": "feature/ui", "commit": {"sha": "bbbb222"}, "protected": False},
            ]
        ),
    ]

    api = _make_api(session)
    branches = api.get_repository_branches()
    assert branches[0] == {
        "name": "main",
        "is_default": True,
        "latest_commit_sha": "aaaa111",
        "protected": True,
    }
    assert branches[1]["is_default"] is False


def test_rate_limit_and_exceeded_handling() -> None:
    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(
        json_data={
            "resources": {
                "core": {"limit": 5000, "remaining": 4950, "used": 50, "reset": 1767225600}
            }
        }
    )
    api = _make_api(session)
    rl = api.get_rate_limit()
    assert rl["limit"] == 5000
    assert rl["remaining"] == 4950
    assert rl["used"] == 50
    assert rl["reset_utc"] is not None

    # HTTP 429 with Retry-After
    session.get.return_value = _mock_response(
        status_code=429,
        json_data={"message": "Secondary rate limit"},
        headers={
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Used": "5000",
            "X-RateLimit-Reset": "1767225600",
            "Retry-After": "60",
        },
        reason="Too Many Requests",
    )
    with pytest.raises(GitHubRateLimitError) as exc_info:
        api.get_repository_info()
    assert exc_info.value.retry_after == 60
    assert "Retry after 60s" in str(exc_info.value)


def test_permission_network_timeout_and_invalid_json_errors() -> None:
    session = MagicMock(spec=requests.Session)
    api = _make_api(session)

    # HTTP 403 non-rate-limit -> PermissionError
    session.get.return_value = _mock_response(
        status_code=403,
        json_data={"message": "Resource not accessible by integration"},
        headers={"X-RateLimit-Remaining": "4999"},
        reason="Forbidden",
    )
    with pytest.raises(GitHubPermissionError, match="403"):
        api.get_repository_info()

    # Invalid JSON
    session.get.return_value = _mock_response(status_code=200, json_error=True)
    with pytest.raises(GitHubAPIError, match="invalid JSON"):
        api.get_repository_info()

    # Timeout
    session.get.side_effect = requests.Timeout("timed out")
    with pytest.raises(GitHubTimeoutError):
        api.get_repository_info()

    # Network error with secret redaction
    session.get.side_effect = requests.ConnectionError(f"Failed using Bearer {FAKE_TOKEN}")
    with pytest.raises(GitHubNetworkError) as net_exc:
        api.get_repository_info()
    assert FAKE_TOKEN not in str(net_exc.value)
    assert "[REDACTED_TOKEN]" in str(net_exc.value)


def test_workflow_runs_retrieval() -> None:
    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(
        json_data={
            "workflow_runs": [
                {
                    "id": 9001,
                    "name": "Daily Automation",
                    "status": "completed",
                    "conclusion": "success",
                    "head_branch": "main",
                    "event": "schedule",
                    "created_at": "2026-12-27T06:00:00Z",
                    "html_url": "https://github.com/octocat/demo/actions/runs/9001",
                }
            ]
        }
    )

    api = _make_api(session)
    runs = api.get_workflow_runs(limit=5, branch="main")
    assert len(runs) == 1
    assert runs[0]["id"] == 9001
    assert runs[0]["conclusion"] == "success"


def test_cli_commands_and_no_token_leak(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_settings = Settings(github_token=FAKE_TOKEN, github_repository="octocat/demo")
    monkeypatch.setattr("automation.github_api.load_config", lambda: fake_settings)

    session = MagicMock(spec=requests.Session)
    session.get.return_value = _mock_response(
        json_data={
            "login": "octocat",
            "name": "Octocat",
            "public_repos": 5,
            "followers": 10,
            "html_url": "https://github.com/octocat",
        }
    )
    monkeypatch.setattr("automation.github_api.requests.Session", lambda: session)

    assert main(["user"]) == 0
    out = capsys.readouterr().out
    assert "Login:        octocat" in out
    assert FAKE_TOKEN not in out

    # Missing token returns clean non-zero error without crashing
    monkeypatch.setattr("automation.github_api.load_config", lambda: Settings())
    assert main(["user"]) == 1
    assert "missing" in capsys.readouterr().err.lower()
