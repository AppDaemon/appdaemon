import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from scripts import create_release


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
    monkeypatch.setattr(create_release, "validate_release_state", lambda: None)

    def associated_pull_requests(session, sha):
        assert session.headers["Authorization"] == "Bearer test-token"
        return [pr, unrelated] if sha in {pr_commit, merge_commit} else [bot_pr] if sha in {bot_commit, bot_merge} else []

    monkeypatch.setattr(create_release, "associated_pull_requests", associated_pull_requests)

    assert create_release.generate_release_text("1.1.0") == (
        "## 1.1.0\n\nNew features\n\n## Merged pull requests\n\n- [#7](https://github.com/AppDaemon/appdaemon/pull/7) A feature (@bob)\n\n## Direct commits\n\n- Alice: 2 commits"
    )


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
        create_release.generate_release_text("1.1.0")
    session.assert_not_called()


@pytest.mark.parametrize("value", [None, ""])
def test_missing_token_exits_with_url(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match="https://github.com/settings/personal-access-tokens/new"):
        create_release.main()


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
