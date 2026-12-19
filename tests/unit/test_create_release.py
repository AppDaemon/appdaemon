import importlib.util
import os
import subprocess
import warnings
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

spec = importlib.util.spec_from_file_location("create_release", Path(__file__).resolve().parents[2] / "scripts" / "create_release.py")
assert spec is not None and spec.loader is not None
create_release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(create_release)


@pytest.mark.parametrize("bot_login", ["dependabot[bot]", "dependabot-preview[bot]"])
@pytest.mark.parametrize("token_env", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_generate_release_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bot_login: str, token_env: str) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv(token_env, "test-token")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=Alice", "-c", "user.email=alice@example.invalid", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init")
    git("commit", "--allow-empty", "-m", "previous release")
    git("tag", "1.0.0")
    git("checkout", "-b", "feature")
    git("commit", "--allow-empty", "--author=Bob <bob@example.invalid>", "-m", "PR change")
    pr_commit = git("rev-parse", "HEAD")
    git("checkout", "-")
    git("commit", "--allow-empty", "-m", "direct change")
    git("merge", "--no-ff", "feature", "-m", "merge PR")
    merge_commit = git("rev-parse", "HEAD")
    git("checkout", "-b", "dependency")
    git("commit", "--allow-empty", f"--author={bot_login} <bot@example.invalid>", "-m", "dependency update")
    bot_commit = git("rev-parse", "HEAD")
    git("checkout", "-")
    git("merge", "--no-ff", "dependency", "-m", "merge dependency PR")
    bot_merge = git("rev-parse", "HEAD")
    git("commit", "--allow-empty", "-m", "another direct change")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "HISTORY.md").write_text("# History\n\n## 1.1.0\n\nNew features\n\n## 1.0.0 (2026-01-01)\n\nOld features\n", encoding="utf-8")
    pr = {
        "number": 7,
        "title": "A feature",
        "html_url": "https://github.com/AppDaemon/appdaemon/pull/7",
        "merged_at": "2026-01-02T00:00:00Z",
        "merge_commit_sha": merge_commit,
        "user": {"login": "bob"},
    }
    unrelated = dict(pr, number=8, merge_commit_sha="not-in-range")
    bot_pr = dict(pr, number=9, merge_commit_sha=bot_merge, user={"login": bot_login})
    monkeypatch.setattr(create_release, "ROOT", tmp_path)
    release_commit = git("rev-parse", "HEAD")
    monkeypatch.setattr(create_release, "validate_release_state", lambda: release_commit)

    def associated_pull_requests(session, sha, *, require_commit=False):
        assert session.headers["Authorization"] == "Bearer test-token"
        assert require_commit == (sha == release_commit)
        return [pr, unrelated] if sha in {pr_commit, merge_commit} else [bot_pr] if sha in {bot_commit, bot_merge} else []

    monkeypatch.setattr(create_release, "associated_pull_requests", associated_pull_requests)

    notes, commit = create_release.generate_release_text("1.1.0", create_release.github_token())
    assert commit == release_commit
    assert notes == ("## 1.1.0\n\nNew features\n\n## Merged pull requests\n\n- [#7](https://github.com/AppDaemon/appdaemon/pull/7) A feature (@bob)\n\n## Direct commits\n\n- Alice: 2 commits")


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    remote = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)

    def run(*args: str, cwd: Path = repo) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=Alice", "-c", "user.email=alice@example.invalid", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    (repo / "tracked").write_text("original", encoding="utf-8")
    run("add", "tracked")
    run("commit", "-m", "master")
    run("remote", "add", "origin", str(remote))
    run("push", "-u", "origin", "master")
    run("switch", "-c", "dev")
    run("commit", "--allow-empty", "-m", "dev")
    run("push", "-u", "origin", "dev")
    monkeypatch.setattr(create_release, "ROOT", repo)
    return repo, remote, run


def test_release_state_accepts_synchronized_dev_ahead_of_master(release_repo) -> None:
    create_release.validate_release_state()


@pytest.mark.parametrize("target", ["master", "--detach"])
def test_release_state_requires_dev(release_repo, target: str) -> None:
    _, _, git = release_repo
    git("switch", target)
    with pytest.raises(ValueError, match="current branch must be dev"):
        create_release.validate_release_state()


@pytest.mark.parametrize("change", ["untracked", "modified", "staged"])
def test_release_state_requires_clean_worktree(release_repo, change: str) -> None:
    repo, _, git = release_repo
    if change == "untracked":
        (repo / "untracked").write_text("new", encoding="utf-8")
    else:
        (repo / "tracked").write_text("modified", encoding="utf-8")
        if change == "staged":
            git("add", "tracked")
    with pytest.raises(ValueError, match="worktree must be clean"):
        create_release.validate_release_state()


@pytest.mark.parametrize("state", ["ahead", "behind", "diverged"])
def test_release_state_requires_dev_to_match_live_remote(release_repo, tmp_path: Path, state: str) -> None:
    _, remote, git = release_repo
    if state in {"behind", "diverged"}:
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "--branch", "dev", str(remote), str(other)], check=True, capture_output=True)
        git("commit", "--allow-empty", "-m", "remote dev", cwd=other)
        git("push", "origin", "dev", cwd=other)
    if state in {"ahead", "diverged"}:
        git("commit", "--allow-empty", "-m", "local dev")
    with pytest.raises(ValueError, match="up to date with origin/dev"):
        create_release.validate_release_state()


def test_release_state_requires_dev_ahead_of_master(release_repo) -> None:
    _, _, git = release_repo
    git("push", "origin", "dev:master")
    with pytest.raises(ValueError, match="ahead of origin/master"):
        create_release.validate_release_state()


@pytest.mark.parametrize("fetch", [False, True])
def test_release_state_rejects_remote_master_changes(release_repo, tmp_path: Path, fetch: bool) -> None:
    _, remote, git = release_repo
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "--branch", "master", str(remote), str(other)], check=True, capture_output=True)
    git("commit", "--allow-empty", "-m", "remote master", cwd=other)
    git("push", "origin", "master", cwd=other)
    if fetch:
        git("fetch", "origin", "master")
    with pytest.raises(ValueError, match="ahead of origin/master" if fetch else "git fetch origin master"):
        create_release.validate_release_state()


def test_release_checks_run_before_generating_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    check = Mock(side_effect=ValueError("not safe to release"))
    session = Mock()
    monkeypatch.setattr(create_release, "validate_release_state", check)
    monkeypatch.setattr(create_release.requests, "Session", session)
    with pytest.raises(ValueError, match="not safe to release"):
        create_release.generate_release_text("1.1.0", "test-token")
    session.assert_not_called()


@pytest.fixture
def bump_repo(release_repo):
    repo, _, git = release_repo
    (repo / "pyproject.toml").write_text('[project]\nname = "appdaemon"\nversion = "1.2.9"\n', encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "HISTORY.md").write_text("# Change Log\n\n## 1.2.9 - Released\n\nExisting notes\n", encoding="utf-8")
    env = os.environ.copy()
    env.pop("UV_LOCKED", None)
    env.pop("UV_FROZEN", None)
    subprocess.run(["uv", "lock", "--offline"], cwd=repo, env=env, check=True, capture_output=True)
    return repo, git


def test_bump_updates_project_lock_and_history_without_releasing(bump_repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    repo, git = bump_repo
    old_lock = (repo / "uv.lock").read_text(encoding="utf-8")
    token = Mock(side_effect=AssertionError("bump must not request a token"))
    post = Mock(side_effect=AssertionError("bump must not create a release"))
    merge = Mock(side_effect=AssertionError("bump must not merge"))
    monkeypatch.setattr(create_release, "github_token", token)
    monkeypatch.setattr(create_release.requests, "post", post)
    monkeypatch.setattr(create_release, "merge_and_push_release", merge)
    monkeypatch.setenv("UV_LOCKED", "true")
    monkeypatch.setenv("UV_FROZEN", "true")
    monkeypatch.setenv("UV_NO_SYNC", "true")

    create_release.main(["--bump"])

    assert 'version = "1.2.10"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
    lock = (repo / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "appdaemon"\nversion = "1.2.10"' in lock
    assert lock == old_lock.replace('version = "1.2.9"', 'version = "1.2.10"')
    assert (repo / "docs" / "HISTORY.md").read_text(encoding="utf-8") == (
        "# Change Log\n\n## 1.2.10\n\n**Features**\n\n**Fixes**\n\n**Breaking Changes**\n\n**Changes in Behavior**\n\n"
        "## 1.2.9 - Released\n\nExisting notes\n"
    )
    assert "Version bumped to 1.2.10" in capsys.readouterr().out
    assert git("branch", "--show-current") == "dev"
    token.assert_not_called()
    post.assert_not_called()
    merge.assert_not_called()


def test_bump_rejects_non_dev_before_modifying_files(bump_repo) -> None:
    repo, git = bump_repo
    git("switch", "master")
    before = [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")]
    with pytest.raises(SystemExit, match="current branch must be dev"):
        create_release.main(["--bump"])
    assert [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")] == before


def test_bump_preserves_history_line_endings(bump_repo) -> None:
    repo, _ = bump_repo
    history = repo / "docs" / "HISTORY.md"
    history.write_bytes(b"# Change Log\r\n\r\n## 1.2.9\r\n\r\nExisting notes\r\n")
    create_release.main(["--bump"])
    updated = history.read_bytes()
    assert b"## 1.2.10\r\n\r\n**Features**" in updated
    assert updated.replace(b"\r\n", b"").find(b"\n") == -1


def test_bump_reports_uv_failure_without_writing_history(bump_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = bump_repo
    history = repo / "docs" / "HISTORY.md"
    before = history.read_bytes()
    original_run = subprocess.run

    def failing_uv(args, **kwargs):
        if args[:2] == ["uv", "version"]:
            raise subprocess.CalledProcessError(1, args, stderr="lock failure")
        return original_run(args, **kwargs)

    monkeypatch.setattr(create_release.subprocess, "run", failing_uv)
    with pytest.raises(SystemExit, match="lock failure.*Check the project file before retrying"):
        create_release.main(["--bump"])
    assert history.read_bytes() == before


@pytest.mark.parametrize("problem", ["version", "history", "lock"])
def test_bump_rejects_invalid_input_without_modifying_files(bump_repo, problem: str) -> None:
    repo, _ = bump_repo
    if problem == "version":
        (repo / "pyproject.toml").write_text('[project]\nname = "appdaemon"\nversion = "1.2.9rc1"\n', encoding="utf-8")
    elif problem == "history":
        (repo / "docs" / "HISTORY.md").write_text("# Change Log\n\n## 1.2.8\n", encoding="utf-8")
    else:
        lock_path = repo / "uv.lock"
        lock_path.write_text(lock_path.read_text(encoding="utf-8").replace('version = "1.2.9"', 'version = "1.2.8"'), encoding="utf-8")
    before = [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")]
    error = {"version": "three-part numeric version", "history": "Latest history version must match", "lock": "uv.lock must contain exactly one"}
    with pytest.raises(SystemExit, match=error[problem]):
        create_release.main(["--bump"])
    assert [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")] == before


def test_bump_and_test_modes_cannot_be_combined(bump_repo) -> None:
    repo, _ = bump_repo
    before = [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")]
    with pytest.raises(SystemExit) as exc:
        create_release.main(["--bump", "--test"])
    assert exc.value.code == 2
    assert [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")] == before


@pytest.mark.parametrize("tag_type", ["missing", "lightweight", "annotated"])
def test_create_draft_release(release_repo, monkeypatch: pytest.MonkeyPatch, tag_type: str) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    commit = git("rev-parse", "HEAD")
    if tag_type == "lightweight":
        git("tag", "1.1.0")
        git("push", "origin", "1.1.0")
    elif tag_type == "annotated":
        git("tag", "-a", "1.1.0", "-m", "release")
        git("push", "origin", "1.1.0")
    response = Mock(status_code=201)
    response.json.return_value = {"draft": True, "tag_name": "1.1.0", "html_url": "https://github.com/AppDaemon/appdaemon/releases/1"}
    post = Mock(return_value=response)
    monkeypatch.setattr(create_release.requests, "post", post)

    assert create_release.create_draft_release("1.1.0", "Release notes", commit, create_release.github_token()) == "https://github.com/AppDaemon/appdaemon/releases/1"
    post.assert_called_once_with(
        f"{create_release.API_URL}/releases",
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Authorization": "Bearer test-token"},
        json={"tag_name": "1.1.0", "target_commitish": commit, "name": "1.1.0", "body": "Release notes", "draft": True},
        timeout=30,
        allow_redirects=False,
    )


def test_main_creates_draft_from_generated_notes(release_repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    repo, remote, git = release_repo
    (repo / "docs").mkdir()
    (repo / "docs" / "HISTORY.md").write_text("## 1.1.0\n\nNew feature\n\n## 1.0.0\n\nOld release\n", encoding="utf-8")
    git("add", "docs/HISTORY.md")
    git("commit", "-m", "history")
    git("tag", "1.0.0", "master")
    git("push", "origin", "dev", "--tags")
    commit = git("rev-parse", "HEAD")
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(create_release, "__version__", "1.1.0")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setattr(create_release, "associated_pull_requests", lambda session, sha, *, require_commit=False: [])
    response = Mock(status_code=201)
    response.json.return_value = {"draft": True, "tag_name": "1.1.0", "html_url": "https://github.com/AppDaemon/appdaemon/releases/1"}
    post = Mock(return_value=response)
    monkeypatch.setattr(create_release.requests, "post", post)

    create_release.main([])

    payload = post.call_args.kwargs["json"]
    assert payload["draft"] is True
    assert payload["tag_name"] == "1.1.0"
    assert payload["target_commitish"] == commit
    assert payload["body"] == "## 1.1.0\n\nNew feature\n\n## Merged pull requests\n\nNone\n\n## Direct commits\n\n- Alice: 2 commits"
    output = capsys.readouterr().out
    assert "Draft release created: https://github.com/AppDaemon/appdaemon/releases/1" in output
    assert "Merged dev into master, pushed master, and returned to dev." in output
    assert git("branch", "--show-current") == "dev"
    assert git("rev-parse", "master") == commit
    assert git("ls-remote", "--heads", "origin", "master").split()[0] == commit


def test_main_reports_draft_creation_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(create_release, "github_token", lambda: "test-token")
    monkeypatch.setattr(create_release, "generate_release_text", lambda *args, **kwargs: ("Release notes", "commit"))
    monkeypatch.setattr(create_release, "validate_merge_state", lambda commit: None)
    monkeypatch.setattr(create_release, "create_draft_release", Mock(side_effect=requests.HTTPError("GitHub validation failed")))
    with pytest.raises(SystemExit, match="Unable to create draft release: GitHub validation failed"):
        create_release.main([])


def test_merge_fast_forwards_stale_local_master(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    git("commit", "--allow-empty", "-m", "another dev commit")
    git("push", "origin", "dev")
    git("push", "origin", "dev^:master")
    git("config", "push.followTags", "true")
    git("tag", "-a", "unrelated", "-m", "do not push")
    commit = git("rev-parse", "HEAD")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))

    create_release.merge_and_push_release(commit)

    assert git("branch", "--show-current") == "dev"
    assert git("rev-parse", "master") == commit
    assert git("ls-remote", "--heads", "origin", "master").split()[0] == commit
    assert git("ls-remote", "--tags", "origin", "unrelated") == ""


def test_merge_state_rejects_local_master_with_unpushed_commits(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    git("switch", "master")
    git("commit", "--allow-empty", "-m", "local master commit")
    git("switch", "dev")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    with pytest.raises(ValueError, match="Local master must exist and be at or behind origin/master"):
        create_release.validate_merge_state(git("rev-parse", "HEAD"))


def test_merge_state_rejects_different_github_master(release_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, git = release_repo
    other_remote = tmp_path / "github.git"
    subprocess.run(["git", "init", "--bare", str(other_remote)], check=True, capture_output=True)
    git("push", str(other_remote), "dev:master")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(other_remote))
    with pytest.raises(ValueError, match="origin/master must match GitHub"):
        create_release.validate_merge_state(git("rev-parse", "HEAD"))


def test_changed_dev_after_draft_does_not_merge(release_repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    _, remote, git = release_repo
    commit = git("rev-parse", "HEAD")
    master = git("rev-parse", "master")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setattr(create_release, "github_token", lambda: "test-token")
    monkeypatch.setattr(create_release, "generate_release_text", lambda *args, **kwargs: ("Release notes", commit))
    response = Mock(status_code=201)
    response.json.return_value = {"draft": True, "tag_name": create_release.__version__, "html_url": "https://github.com/AppDaemon/appdaemon/releases/1"}

    def post(*args, **kwargs):
        git("commit", "--allow-empty", "-m", "change after draft")
        return response

    monkeypatch.setattr(create_release.requests, "post", post)
    with pytest.raises(SystemExit, match="Unable to merge dev into master and push"):
        create_release.main([])
    assert "Draft release created: https://github.com/AppDaemon/appdaemon/releases/1" in capsys.readouterr().out
    assert git("branch", "--show-current") == "dev"
    assert git("rev-parse", "master") == master
    assert git("ls-remote", "--heads", "origin", "master").split()[0] == master


@pytest.mark.parametrize("restore_fails", [False, True])
def test_failed_push_reports_error_and_attempts_return_to_dev(release_repo, monkeypatch: pytest.MonkeyPatch, restore_fails: bool) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    original_git = create_release.git

    def failing_git(*args: str, timeout: float | None = None) -> str:
        if args[0] == "push":
            raise subprocess.CalledProcessError(1, args, stderr="push rejected")
        if args == ("switch", "dev") and restore_fails:
            raise subprocess.CalledProcessError(1, args, stderr="switch rejected")
        return original_git(*args, timeout=timeout)

    monkeypatch.setattr(create_release, "git", failing_git)
    commit = git("rev-parse", "HEAD")
    with pytest.raises(ValueError) as exc:
        create_release.merge_and_push_release(commit)
    assert "push rejected" in str(exc.value)
    assert "Local master was advanced" in str(exc.value)
    if restore_fails:
        assert "switch rejected" in str(exc.value)
    assert git("branch", "--show-current") == ("master" if restore_fails else "dev")
    assert git("rev-parse", "master") == commit
    assert git("ls-remote", "--heads", "origin", "master").split()[0] != commit


def test_successful_push_reports_failure_to_return_to_dev(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    original_git = create_release.git

    def failing_switch(*args: str, timeout: float | None = None) -> str:
        if args == ("switch", "dev"):
            raise subprocess.CalledProcessError(1, args, stderr="switch rejected")
        return original_git(*args, timeout=timeout)

    monkeypatch.setattr(create_release, "git", failing_switch)
    commit = git("rev-parse", "HEAD")
    with pytest.raises(ValueError, match="master was pushed, but switching back to dev failed"):
        create_release.merge_and_push_release(commit)
    assert git("branch", "--show-current") == "master"
    assert git("ls-remote", "--heads", "origin", "master").split()[0] == commit


def test_create_draft_rejects_tag_on_different_commit(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    git("tag", "-a", "1.1.0", "master", "-m", "old release")
    git("push", "origin", "1.1.0")
    post = Mock()
    monkeypatch.setattr(create_release.requests, "post", post)
    with pytest.raises(ValueError, match="already points to a different commit"):
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")
    post.assert_not_called()


def test_create_draft_rejects_changed_dev(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    post = Mock()
    monkeypatch.setattr(create_release.requests, "post", post)
    with pytest.raises(ValueError, match="dev changed"):
        create_release.create_draft_release("1.1.0", "Release notes", "old-commit", "test-token")
    post.assert_not_called()


def test_test_mode_only_prints_notes_on_dirty_non_dev_branch(release_repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    repo, remote, git = release_repo
    git("switch", "-c", "testing")
    (repo / "docs").mkdir()
    (repo / "docs" / "HISTORY.md").write_text("## 1.1.0\n\nTest release\n\n## 1.0.0\n\nOld release\n", encoding="utf-8")
    git("add", "docs/HISTORY.md")
    git("commit", "-m", "history")
    git("tag", "1.0.0", "master")
    commit = git("rev-parse", "HEAD")
    (repo / "tracked").write_text("uncommitted change", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(create_release, "__version__", "1.1.0")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    guard = Mock(side_effect=AssertionError("branch checks must be skipped"))
    monkeypatch.setattr(create_release, "validate_release_state", guard)

    def associated_pull_requests(session, sha, *, require_commit=False):
        assert not require_commit
        return []

    monkeypatch.setattr(create_release, "associated_pull_requests", associated_pull_requests)
    original_git = create_release.git

    def read_only_git(*args: str, timeout: float | None = None) -> str:
        assert args[0] in {"rev-parse", "merge-base", "log"}
        return original_git(*args, timeout=timeout)

    monkeypatch.setattr(create_release, "git", read_only_git)
    post = Mock(side_effect=AssertionError("test mode must not create a release"))
    monkeypatch.setattr(create_release.requests, "post", post)
    merge = Mock(side_effect=AssertionError("test mode must not merge"))
    monkeypatch.setattr(create_release, "merge_and_push_release", merge)

    create_release.main(["--test"])

    guard.assert_not_called()
    post.assert_not_called()
    merge.assert_not_called()
    assert "Test release" in capsys.readouterr().out
    assert git("branch", "--show-current") == "testing"
    assert git("rev-parse", "HEAD") == commit
    assert git("status", "--porcelain") == "M tracked"
    assert git("ls-remote", "--heads", "origin", "master").split()[0] == git("rev-parse", "master")


def test_test_mode_is_in_help_and_old_option_is_rejected(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        create_release.main(["--help"])
    assert exc.value.code == 0
    assert "--test" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        create_release.main(["--skip-branch-checks"])
    assert exc.value.code == 2


def test_create_draft_requires_same_github_dev(release_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, git = release_repo
    other_remote = tmp_path / "other.git"
    subprocess.run(["git", "init", "--bare", str(other_remote)], check=True, capture_output=True)
    git("push", str(other_remote), "master:master", "master:dev")
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(other_remote))
    post = Mock()
    monkeypatch.setattr(create_release.requests, "post", post)
    with pytest.raises(ValueError, match="GitHub's dev branch does not match"):
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")
    post.assert_not_called()


@pytest.mark.parametrize("status", [403, 404])
def test_create_draft_explains_permissions(release_repo, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(create_release.requests, "post", Mock(return_value=Mock(status_code=status)))
    with pytest.raises(requests.HTTPError, match="Contents read and write"):
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_create_draft_reports_invalid_token(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setattr(create_release.requests, "post", Mock(return_value=Mock(status_code=401)))
    with pytest.raises(requests.HTTPError, match="GitHub rejected the token.*HTTP 401") as exc:
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "sensitive-test-token")
    assert "sensitive-test-token" not in str(exc.value)


def test_create_draft_reports_github_validation_details(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    response = Mock(status_code=422)
    response.json.return_value = {
        "message": "Validation Failed",
        "errors": [
            {"resource": "Release", "field": "target_commitish", "code": "invalid", "message": "The commit does not exist"},
            "Another validation error",
        ],
    }
    monkeypatch.setattr(create_release.requests, "post", Mock(return_value=response))
    with pytest.raises(requests.HTTPError) as exc:
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")
    assert "HTTP 422" in str(exc.value)
    assert "target_commitish: invalid: The commit does not exist" in str(exc.value)
    assert "Another validation error" in str(exc.value)


def test_create_draft_reports_non_json_validation_error(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    response = Mock(status_code=422)
    response.json.side_effect = requests.exceptions.JSONDecodeError("Invalid JSON", "", 0)
    monkeypatch.setattr(create_release.requests, "post", Mock(return_value=response))
    with pytest.raises(requests.HTTPError, match="422.*without JSON validation details"):
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_create_draft_reports_uncertain_network_failure(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(create_release.requests, "post", Mock(side_effect=requests.Timeout()))
    with pytest.raises(requests.RequestException, match="may have created the draft"):
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_create_draft_rejects_invalid_success_response(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(create_release, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    response = Mock(status_code=201)
    response.json.return_value = {"draft": False, "tag_name": "1.1.0"}
    monkeypatch.setattr(create_release.requests, "post", Mock(return_value=response))
    with pytest.raises(ValueError, match="check whether the draft was created"):
        create_release.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_missing_token_prints_instructions_before_masked_prompt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(create_release.sys.stdin, "isatty", lambda: True)

    def prompt(message):
        assert message == "GitHub token: "
        instructions = capsys.readouterr().out
        assert "https://github.com/settings/personal-access-tokens/new" in instructions
        assert "Resource owner to AppDaemon" in instructions
        assert "Only select repositories, then appdaemon" in instructions
        assert "find Contents and select Read and write" in instructions
        assert "Ctrl+F to find Contents" in instructions
        assert "Workflows write access" in instructions
        return "test-token"

    monkeypatch.setattr(create_release.getpass, "getpass", prompt)
    assert create_release.github_token() == "test-token"
    assert "test-token" not in capsys.readouterr().out


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_token_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(create_release.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(create_release.getpass, "getpass", lambda prompt: value)
    with pytest.raises(ValueError, match="token cannot be empty"):
        create_release.github_token()


def test_missing_token_without_terminal_exits(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(create_release.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit, match="No interactive terminal"):
        create_release.main([])
    assert "https://github.com/settings/personal-access-tokens/new" in capsys.readouterr().out


def test_token_prompt_refuses_echoing_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(create_release.sys.stdin, "isatty", lambda: True)

    def insecure_prompt(message):
        warnings.warn("Cannot disable echo", create_release.getpass.GetPassWarning)
        return "test-token"

    monkeypatch.setattr(create_release.getpass, "getpass", insecure_prompt)
    with pytest.raises(ValueError, match="Unable to read the token securely"):
        create_release.github_token()


def test_environment_token_skips_prompt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    prompt = Mock()
    monkeypatch.setattr(create_release.getpass, "getpass", prompt)
    assert create_release.github_token() == "test-token"
    prompt.assert_not_called()
    assert capsys.readouterr().out == ""


def test_history_version_must_match() -> None:
    with pytest.raises(ValueError, match="does not match"):
        create_release.history_section("## 2.0.0\n\nNew\n\n## 1.0.0\n", "1.1.0")


def test_associated_pull_requests_pagination() -> None:
    first = Mock(status_code=200)
    first.json.return_value = [{"number": number} for number in range(100)]
    last = Mock(status_code=200)
    last.json.return_value = [{"number": 100}]
    session = Mock(spec=requests.Session)
    session.get.side_effect = [first, last]

    assert len(create_release.associated_pull_requests(session, "abc")) == 101
    assert session.get.call_args.kwargs["params"]["page"] == 2


def test_github_errors_are_not_ignored() -> None:
    response = Mock(status_code=403)
    response.raise_for_status.side_effect = requests.HTTPError("forbidden")
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(requests.HTTPError, match="forbidden"):
        create_release.associated_pull_requests(session, "abc")


def test_associated_pull_requests_reports_invalid_token() -> None:
    response = Mock(status_code=401)
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(requests.HTTPError, match="GitHub rejected the token.*HTTP 401"):
        create_release.associated_pull_requests(session, "abc")


@pytest.mark.parametrize(
    ("status", "headers", "message"),
    [(403, {"X-RateLimit-Remaining": "0"}, ""), (403, {}, "secondary rate limit"), (429, {}, "")],
)
def test_rate_limit_explains_authentication(status: int, headers: dict, message: str) -> None:
    response = Mock(status_code=status, headers=headers)
    response.json.return_value = {"message": message}
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(requests.HTTPError, match="Set GH_TOKEN or GITHUB_TOKEN"):
        create_release.associated_pull_requests(session, "abc")


def test_unknown_local_commit_is_reported(capsys: pytest.CaptureFixture) -> None:
    response = Mock(status_code=422)
    response.json.return_value = {"message": "No commit found for SHA: abc"}
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    assert create_release.associated_pull_requests(session, "abc") == []
    assert "no PR association is available" in capsys.readouterr().err


def test_unknown_release_commit_is_rejected() -> None:
    response = Mock(status_code=422)
    response.json.return_value = {"message": "No commit found for SHA: abc"}
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(ValueError, match="Push a branch containing this commit"):
        create_release.associated_pull_requests(session, "abc", require_commit=True)
