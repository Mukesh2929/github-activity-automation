"""Unit and optional integration tests for Phase 6 GitAutomation."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from automation.git_automation import (
    AuthenticationError,
    ConfirmationRequiredError,
    EmptyCommitError,
    GitAutomation,
    GitCommandError,
    GitNotInstalledError,
    GitTimeoutError,
    InvalidRepositoryError,
    MergeConflictError,
    PathValidationError,
    RemoteError,
    SensitiveFileError,
    is_sensitive_path,
    main,
)


def _proc(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _make_git_mock(responses: dict[tuple[str, ...], subprocess.CompletedProcess[str]]):
    """Build a fake subprocess.run callable keyed by Git argument prefix."""
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("shell") is False, "shell=True is strictly forbidden!"
        git_args = cmd[1:]
        calls.append(git_args)
        for key, resp in responses.items():
            if tuple(git_args[: len(key)]) == key:
                return resp
        return _proc(cmd, returncode=0, stdout="", stderr="")

    return fake_run, calls


def test_git_not_installed_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    with pytest.raises(GitNotInstalledError, match="not installed"):
        git.check_git_installed()


def test_repository_validation_and_invalid_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    missing_dir = tmp_path / "missing"
    git_missing = GitAutomation(repo_path=missing_dir, default_remote="origin", default_branch="main")
    with pytest.raises(InvalidRepositoryError, match="does not exist"):
        git_missing.validate_repository()

    fake_fail, _ = _make_git_mock(
        {("rev-parse", "--is-inside-work-tree"): _proc([], returncode=128, stderr="not a git repo")}
    )
    monkeypatch.setattr(subprocess, "run", fake_fail)
    git_invalid = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")
    with pytest.raises(InvalidRepositoryError, match="not a valid Git repository"):
        git_invalid.validate_repository()

    fake_ok, _ = _make_git_mock(
        {("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n")}
    )
    monkeypatch.setattr(subprocess, "run", fake_ok)
    assert git_invalid.validate_repository() == tmp_path.resolve()


def test_branch_status_changed_files_and_detached_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    porcelain = "\0".join(
        [
            "# branch.head main",
            "# branch.upstream origin/main",
            "# branch.ab +2 -1",
            "1 M. N... 100644 100644 100644 aaa bbb automation/daily report.py",
            "1 .M N... 100644 100644 100644 aaa bbb config.py",
            "1 A. N... 000000 100644 100644 000 bbb reports/daily/2026-12-27.md",
            "1 D. N... 100644 000000 000000 aaa 000 old_file.txt",
            "? notes.txt",
            "",
        ]
    )
    fake_run, _ = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], stdout="main\n"),
            ("status", "--porcelain=v2"): _proc([], stdout=porcelain),
            ("remote",): _proc([], stdout="origin\n"),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_run)

    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")
    assert git.get_current_branch() == "main"

    status = git.get_repository_status()
    assert status["branch"] == "main"
    assert status["is_detached"] is False
    assert status["upstream"] == "origin/main"
    assert status["ahead"] == 2
    assert status["behind"] == 1
    assert status["has_remote"] is True
    assert status["is_clean"] is False
    assert "automation/daily report.py" in status["staged"]
    assert "config.py" in status["modified"]
    assert "reports/daily/2026-12-27.md" in status["added"]
    assert "old_file.txt" in status["deleted"]
    assert status["untracked"] == ["notes.txt"]

    # Detached HEAD returns None
    fake_detached, _ = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], returncode=1),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_detached)
    assert git.get_current_branch() is None


def test_selective_staging_dry_run_and_unstage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    target = tmp_path / "automation" / "demo.py"
    target.parent.mkdir(parents=True)
    target.write_text("print('ok')\n", encoding="utf-8")

    fake_run, calls = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("rev-parse", "--verify", "HEAD"): _proc([], returncode=0),
            ("ls-files",): _proc([], returncode=1),
            ("check-ignore",): _proc([], returncode=1),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    # Dry-run must NOT call git add
    dry = git.stage_files(["automation/demo.py"], dry_run=True)
    assert dry == {"dry_run": True, "files": ["automation/demo.py"]}
    assert not any(c[0] == "add" for c in calls)

    # Real stage calls git add -- <file>
    staged = git.stage_files(["automation/demo.py"], dry_run=False)
    assert staged == {"dry_run": False, "files": ["automation/demo.py"]}
    assert ["add", "--", "automation/demo.py"] in calls

    # Unstage calls git reset HEAD -- <file>
    unstaged = git.unstage_files(["automation/demo.py"], dry_run=False)
    assert unstaged == {"dry_run": False, "files": ["automation/demo.py"]}
    assert ["reset", "HEAD", "--", "automation/demo.py"] in calls


@pytest.mark.parametrize(
    "bad_path",
    [".env", ".env.local", "keys/server.pem", "id_rsa", "credentials.json", "service-account-prod.json"],
)
def test_sensitive_file_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_path: str
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    file_path = tmp_path / bad_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text("placeholder", encoding="utf-8")

    fake_run, _ = _make_git_mock(
        {("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n")}
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    assert is_sensitive_path(bad_path) is True
    assert is_sensitive_path(".env.example") is False

    with pytest.raises(SensitiveFileError, match="Refusing to stage sensitive file"):
        git.stage_files([bad_path])


def test_path_traversal_and_directory_staging_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    fake_run, _ = _make_git_mock(
        {("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n")}
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    with pytest.raises(PathValidationError, match="escapes repository"):
        git.stage_files(["../outside.txt"])

    with pytest.raises(PathValidationError, match="entire repository root"):
        git.stage_files(["."])

    with pytest.raises(PathValidationError, match="At least one"):
        git.stage_files([])


def test_commit_creation_message_generation_and_empty_prevention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    porcelain_staged = "\0".join(
        [
            "# branch.head main",
            "1 A. N... 000000 100644 100644 000 bbb reports/daily/2026-12-27.md",
            "",
        ]
    )
    fake_run, calls = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("status", "--porcelain=v2"): _proc([], stdout=porcelain_staged),
            ("remote",): _proc([], stdout="origin\n"),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    assert git.generate_commit_message() == "Update daily progress report (2026-12-27)"

    dry = git.commit_changes(dry_run=True)
    assert dry["dry_run"] is True
    assert not any(c[0] == "commit" for c in calls)

    res = git.commit_changes(message="Add daily report")
    assert res["message"] == "Add daily report"
    assert ["commit", "-m", "Add daily report"] in calls

    # Empty commit must be prevented
    fake_clean, _ = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("status", "--porcelain=v2"): _proc([], stdout="# branch.head main\0"),
            ("remote",): _proc([], stdout=""),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_clean)
    with pytest.raises(EmptyCommitError, match="No staged changes"):
        git.commit_changes(message="Should fail")


def test_recent_commits_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    log_line = "\x1f".join(
        ["abc123def456", "abc123d", "Developer", "2026-12-27T12:00:00+00:00", "Add module | core"]
    )
    fake_run, _ = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("log",): _proc([], stdout=log_line + "\n"),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    commits = git.get_recent_commits(limit=5)
    assert commits == [
        {
            "hash": "abc123def456",
            "short_hash": "abc123d",
            "author": "Developer",
            "date": "2026-12-27T12:00:00+00:00",
            "subject": "Add module | core",
        }
    ]


def test_push_and_pull_require_confirmation_and_never_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    fake_run, calls = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], stdout="main\n"),
            ("status", "--porcelain=v2"): _proc([], stdout="# branch.head main\0"),
            ("remote",): _proc([], stdout="origin\n"),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    with pytest.raises(ConfirmationRequiredError, match="Push requires"):
        git.push_changes()

    with pytest.raises(ConfirmationRequiredError, match="Pull requires"):
        git.pull_changes()

    push_dry = git.push_changes(dry_run=True)
    assert push_dry["command"] == "git push origin main"
    assert "--force" not in push_dry["command"]

    git.push_changes(confirm=True)
    assert ["push", "origin", "main"] in calls

    git.pull_changes(confirm=True)
    assert ["pull", "--ff-only", "origin", "main"] in calls

    # Missing remote raises RemoteError
    fake_no_remote, _ = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], stdout="main\n"),
            ("remote",): _proc([], stdout=""),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_no_remote)
    with pytest.raises(RemoteError, match="not configured"):
        git.push_changes(confirm=True)


def test_git_error_classification_and_secret_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")

    fake_auth, _ = _make_git_mock(
        {
            ("rev-parse",): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], stdout="main\n"),
            ("remote",): _proc([], stdout="origin\n"),
            ("push",): _proc(
                [],
                returncode=128,
                stderr="fatal: Authentication failed for 'https://ghp_SecretToken1234567890abcdef@github.com/u/r.git'",
            ),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_auth)
    with pytest.raises(AuthenticationError) as auth_exc:
        git.push_changes(confirm=True)
    assert "ghp_SecretToken1234567890abcdef" not in str(auth_exc.value)
    assert "[REDACTED]" in str(auth_exc.value)

    fake_conflict, _ = _make_git_mock(
        {
            ("rev-parse",): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], stdout="main\n"),
            ("remote",): _proc([], stdout="origin\n"),
            ("status",): _proc([], stdout="# branch.head main\0"),
            ("pull",): _proc([], returncode=128, stderr="fatal: Not possible to fast-forward, aborting."),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_conflict)
    with pytest.raises(MergeConflictError):
        git.pull_changes(confirm=True)

    def raise_timeout(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(GitTimeoutError):
        git.validate_repository()

    fake_unknown, _ = _make_git_mock(
        {
            ("rev-parse",): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("log",): _proc([], returncode=1, stderr="fatal: unexpected git error"),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_unknown)
    with pytest.raises(GitCommandError, match="unexpected git error") as cmd_exc:
        git.get_recent_commits(limit=5)
    assert cmd_exc.value.returncode == 1


def test_cli_status_stage_dry_run_and_push_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "git")
    demo = tmp_path / "sample.py"
    demo.write_text("x = 1\n", encoding="utf-8")

    fake_run, _ = _make_git_mock(
        {
            ("rev-parse", "--is-inside-work-tree"): _proc([], stdout=f"true\n{tmp_path}\n"),
            ("symbolic-ref",): _proc([], stdout="main\n"),
            ("status", "--porcelain=v2"): _proc([], stdout="# branch.head main\0? sample.py\0"),
            ("remote",): _proc([], stdout="origin\n"),
            ("ls-files",): _proc([], returncode=1),
            ("check-ignore",): _proc([], returncode=1),
        }
    )
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert main(["--repo", str(tmp_path), "status"]) == 0
    assert "Branch:     main" in capsys.readouterr().out

    assert main(["--repo", str(tmp_path), "stage", "--files", "sample.py", "--dry-run"]) == 0
    assert "Would stage 1 file(s): sample.py" in capsys.readouterr().out

    assert main(["--repo", str(tmp_path), "push"]) == 1
    assert "explicit confirmation" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("git") is None, reason="git executable is not installed")
def test_real_temp_git_repository_workflow(tmp_path: Path) -> None:
    """End-to-end integration test executed automatically when Git is available."""
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, shell=False)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True, shell=False)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, shell=False)

    sample = tmp_path / "hello.txt"
    sample.write_text("hello world\n", encoding="utf-8")

    git = GitAutomation(repo_path=tmp_path, default_remote="origin", default_branch="main")
    git.stage_files(["hello.txt"])
    git.commit_changes(message="Initial test commit")
    commits = git.get_recent_commits(limit=1)
    assert commits[0]["subject"] == "Initial test commit"
