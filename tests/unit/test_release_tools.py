import importlib.util
import os
import subprocess
import warnings
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

spec = importlib.util.spec_from_file_location("release_tools", Path(__file__).resolve().parents[2] / "scripts" / "release_tools.py")
assert spec is not None and spec.loader is not None
release_tools = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_tools)


def test_status_reports_published_versions_without_releasing(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    github_tags = [{"name": "4.5.9"}, {"name": "4.6.0rc1"}] + [{"name": "other"}] * 98
    responses = {
        f"{release_tools.API_URL}/tags": [github_tags, [{"name": "4.6.0"}]],
        release_tools.DOCKER_TAGS_URL: [{"results": [{"name": "dev"}, {"name": "latest"}, {"name": "4.5.9"}, {"name": "4.6.0b1"}]}],
        release_tools.PYPI_URL: [{"info": {"version": "4.5.9"}}],
        release_tools.DOCS_VERSIONS_URL: [
            {"results": [
                {"slug": "latest", "type": "branch", "active": True, "built": True},
                {"slug": "stable", "type": "tag", "active": True, "built": True, "aliases": [{"slug": "4.5.9", "active": True, "built": True}]},
                {"slug": "4.6.0", "type": "tag", "active": True, "built": False},
            ]}
        ],
    }

    def get(url, **kwargs):
        assert kwargs["timeout"] == 30
        response = Mock()
        response.json.return_value = responses[url].pop(0)
        return response

    monkeypatch.setattr(release_tools.requests, "get", get)
    monkeypatch.setattr(release_tools, "github_token", Mock(side_effect=AssertionError("status must not request a token")))
    monkeypatch.setattr(release_tools, "git", Mock(side_effect=AssertionError("status must not invoke Git")))
    monkeypatch.setattr(release_tools.requests, "post", Mock(side_effect=AssertionError("status must not create a release")))

    release_tools.main(["status"])

    assert capsys.readouterr().out.splitlines() == [
        "GitHub tag: 4.6.0",
        "Docker Hub tag: 4.6.0b1 (does not match GitHub)",
        "PyPI version: 4.5.9 (does not match GitHub)",
        "Read the Docs version: 4.5.9 (does not match GitHub)",
    ]


@pytest.mark.parametrize(("tty", "no_color"), [(True, False), (False, False), (True, True)])
def test_status_highlights_only_versions_that_differ_from_github(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, tty: bool, no_color: bool
) -> None:
    if no_color:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(release_tools.sys.stdout, "isatty", lambda: tty)
    responses = {
        f"{release_tools.API_URL}/tags": [{"name": "v4.6.0"}],
        release_tools.DOCKER_TAGS_URL: {"results": [{"name": "4.6.0"}]},
        release_tools.PYPI_URL: {"info": {"version": "4.5.9"}},
        release_tools.DOCS_VERSIONS_URL: {"results": [{"slug": "4.6.0rc1", "type": "tag", "active": True, "built": True}]},
    }

    def get(url, **kwargs):
        response = Mock()
        response.json.return_value = responses[url]
        return response

    monkeypatch.setattr(release_tools.requests, "get", get)
    release_tools.main(["status"])

    red, reset = ("\033[31m", "\033[0m") if tty and not no_color else ("", "")
    assert capsys.readouterr().out.splitlines() == [
        "GitHub tag: v4.6.0",
        "Docker Hub tag: 4.6.0",
        f"PyPI version: {red}4.5.9 (does not match GitHub){reset}",
        f"Read the Docs version: {red}4.6.0rc1 (does not match GitHub){reset}",
    ]


def test_status_reports_unavailable_comparison_when_github_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    def get(url, **kwargs):
        if url == f"{release_tools.API_URL}/tags":
            raise requests.Timeout("GitHub timed out")
        response = Mock()
        response.json.return_value = (
            {"results": [{"name": "4.6.0"}]} if url == release_tools.DOCKER_TAGS_URL else
            {"info": {"version": "4.6.0"}} if url == release_tools.PYPI_URL else
            {"results": [{"slug": "4.6.0", "type": "tag", "active": True, "built": True}]}
        )
        return response

    monkeypatch.setattr(release_tools.requests, "get", get)
    with pytest.raises(SystemExit, match="GitHub tag"):
        release_tools.main(["status"])
    output = capsys.readouterr()
    assert "GitHub tag: GitHub timed out" in output.err
    assert output.out.splitlines() == [
        "Docker Hub tag: 4.6.0 (comparison unavailable)",
        "PyPI version: 4.6.0 (comparison unavailable)",
        "Read the Docs version: 4.6.0 (comparison unavailable)",
    ]


def test_status_reports_other_services_when_one_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    def get(url, **kwargs):
        if url == release_tools.DOCKER_TAGS_URL:
            raise requests.Timeout("Docker timed out")
        response = Mock()
        response.json.return_value = (
            [{"name": "4.6.0"}] if url.endswith("/tags") else
            {"info": {"version": "4.6.0"}} if url == release_tools.PYPI_URL else
            {"results": [{"slug": "4.6.0", "type": "tag", "active": True, "built": True}]}
        )
        return response

    monkeypatch.setattr(release_tools.requests, "get", get)
    with pytest.raises(SystemExit, match="Docker Hub tag"):
        release_tools.main(["status"])
    output = capsys.readouterr()
    assert "Docker Hub tag: Docker timed out" in output.err
    assert "GitHub tag: 4.6.0" in output.out
    assert "PyPI version: 4.6.0" in output.out
    assert "Read the Docs version: 4.6.0" in output.out


@pytest.mark.parametrize(
    ("url", "offset", "next_params"),
    [
        (release_tools.DOCKER_TAGS_URL, False, {"page": 2, "page_size": 100}),
        (release_tools.DOCS_VERSIONS_URL, True, {"offset": 100, "limit": 100}),
    ],
)
def test_status_paginates_service_results(monkeypatch: pytest.MonkeyPatch, url: str, offset: bool, next_params: dict) -> None:
    pages = [{"results": [{"name": "old"}] * 100}, {"results": [{"name": "new"}]}]
    get = Mock()
    get.side_effect = [Mock(json=Mock(return_value=page)) for page in pages]
    monkeypatch.setattr(release_tools.requests, "get", get)

    results = release_tools.paged_results(url, source="service", results_key="results", offset=offset)

    assert results[-1] == {"name": "new"}
    assert get.call_args_list[1].kwargs["params"] == next_params


def test_status_rejects_malformed_service_response(monkeypatch: pytest.MonkeyPatch) -> None:
    response = Mock()
    response.json.return_value = {"results": "not a list"}
    monkeypatch.setattr(release_tools.requests, "get", Mock(return_value=response))
    with pytest.raises(ValueError, match="Unexpected response from Docker Hub"):
        release_tools.paged_results(release_tools.DOCKER_TAGS_URL, source="Docker Hub", results_key="results")


@pytest.mark.parametrize(
    "args",
    [[], ["--test"], ["--status"], ["--bump"], ["status", "--test"], ["bump", "--test"], ["draft", "status"], ["status", "bump"]],
)
def test_invalid_release_commands_are_rejected(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release_tools, "github_token", Mock(side_effect=AssertionError("invalid arguments must not request a token")))
    monkeypatch.setattr(release_tools, "bump_version", Mock(side_effect=AssertionError("invalid arguments must not bump")))
    monkeypatch.setattr(release_tools, "release_status", Mock(side_effect=AssertionError("invalid arguments must not fetch status")))
    with pytest.raises(SystemExit) as exc:
        release_tools.main(args)
    assert exc.value.code == 2


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Bump actions/checkout from 4 to 5", "- actions/checkout: 4 -> 5"),
        ("build(deps): bump python from `a4ad86f` to `9a7b46d`", "- python: `a4ad86f` -> `9a7b46d`"),
        ("build(deps): bump aiohttp from 3.9 to 3.10 in /apps", "- aiohttp: 3.9 -> 3.10"),
    ],
)
def test_package_update_formats_dependabot_titles(title: str, expected: str) -> None:
    assert release_tools.package_update(title) == expected


def test_package_update_rejects_unrecognized_title() -> None:
    with pytest.raises(ValueError, match="Unable to extract a package update"):
        release_tools.package_update("Update the dependency group")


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
    git("checkout", "-b", "second-dependency")
    git("commit", "--allow-empty", f"--author={bot_login} <bot@example.invalid>", "-m", "another dependency update")
    second_bot_commit = git("rev-parse", "HEAD")
    git("checkout", "-")
    git("merge", "--no-ff", "second-dependency", "-m", "merge second dependency PR")
    second_bot_merge = git("rev-parse", "HEAD")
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
    bot_pr = dict(
        pr, number=9, title="build(deps): bump aiohttp from 3.9.0 to 3.10.0",
        html_url="https://github.com/AppDaemon/appdaemon/pull/9", merge_commit_sha=bot_merge, user={"login": bot_login},
    )
    second_bot_pr = dict(
        pr, number=3, title="build(deps-dev): update uv-build requirement from <0.13.0,>=0.9.26 to >=0.9.26,<0.15.0",
        html_url="https://github.com/AppDaemon/appdaemon/pull/3", merge_commit_sha=second_bot_merge, user={"login": bot_login},
    )
    unmerged_bot_pr = dict(bot_pr, number=10, merged_at=None)
    monkeypatch.setattr(release_tools, "ROOT", tmp_path)
    release_commit = git("rev-parse", "HEAD")
    monkeypatch.setattr(release_tools, "validate_release_state", lambda: release_commit)

    def associated_pull_requests(session, sha, *, require_commit=False):
        assert session.headers["Authorization"] == "Bearer test-token"
        assert require_commit == (sha == release_commit)
        if sha in {pr_commit, merge_commit}:
            return [pr, unrelated]
        if sha in {bot_commit, bot_merge}:
            return [bot_pr, unmerged_bot_pr]
        if sha in {second_bot_commit, second_bot_merge}:
            return [second_bot_pr]
        return []

    monkeypatch.setattr(release_tools, "associated_pull_requests", associated_pull_requests)

    notes, commit = release_tools.generate_release_text("1.1.0", release_tools.github_token())
    assert commit == release_commit
    assert notes == (
        "## 1.1.0\n\nNew features\n\n"
        "## Merged pull requests\n\n- [#7](https://github.com/AppDaemon/appdaemon/pull/7) A feature (@bob)\n\n"
        "## Package Updates\n\n"
        "- uv-build: <0.13.0,>=0.9.26 -> >=0.9.26,<0.15.0\n"
        "- aiohttp: 3.9.0 -> 3.10.0\n\n"
        "## Direct commits\n\n- Alice: 2 commits"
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
    monkeypatch.setattr(release_tools, "ROOT", repo)
    return repo, remote, run


def test_release_state_accepts_synchronized_dev_ahead_of_master(release_repo) -> None:
    release_tools.validate_release_state()


@pytest.mark.parametrize("target", ["master", "--detach"])
def test_release_state_requires_dev(release_repo, target: str) -> None:
    _, _, git = release_repo
    git("switch", target)
    with pytest.raises(ValueError, match="current branch must be dev"):
        release_tools.validate_release_state()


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
        release_tools.validate_release_state()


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
        release_tools.validate_release_state()


def test_release_state_requires_dev_ahead_of_master(release_repo) -> None:
    _, _, git = release_repo
    git("push", "origin", "dev:master")
    with pytest.raises(ValueError, match="ahead of origin/master"):
        release_tools.validate_release_state()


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
        release_tools.validate_release_state()


def test_release_checks_run_before_generating_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    check = Mock(side_effect=ValueError("not safe to release"))
    session = Mock()
    monkeypatch.setattr(release_tools, "validate_release_state", check)
    monkeypatch.setattr(release_tools.requests, "Session", session)
    with pytest.raises(ValueError, match="not safe to release"):
        release_tools.generate_release_text("1.1.0", "test-token")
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
    git("push", "origin", "dev:master")
    assert git("rev-parse", "master") != git("rev-parse", "HEAD")
    old_lock = (repo / "uv.lock").read_text(encoding="utf-8")
    token = Mock(side_effect=AssertionError("bump must not request a token"))
    post = Mock(side_effect=AssertionError("bump must not create a release"))
    monkeypatch.setattr(release_tools, "github_token", token)
    monkeypatch.setattr(release_tools.requests, "post", post)
    monkeypatch.setenv("UV_LOCKED", "true")
    monkeypatch.setenv("UV_FROZEN", "true")
    monkeypatch.setenv("UV_NO_SYNC", "true")

    release_tools.main(["bump"])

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
    assert git("rev-parse", "master") == git("rev-parse", "HEAD")
    token.assert_not_called()
    post.assert_not_called()


def test_bump_fetch_failure_does_not_modify_version_files(bump_repo) -> None:
    repo, git = bump_repo
    git("update-ref", "refs/heads/master", git("rev-parse", "HEAD"))
    paths = ("pyproject.toml", "uv.lock", "docs/HISTORY.md")
    before = [(repo / path).read_bytes() for path in paths]

    with pytest.raises(SystemExit, match="Git failed"):
        release_tools.main(["bump"])

    assert [(repo / path).read_bytes() for path in paths] == before


def test_bump_rejects_non_dev_before_modifying_files(bump_repo) -> None:
    repo, git = bump_repo
    git("switch", "master")
    before = [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")]
    with pytest.raises(SystemExit, match="current branch must be dev"):
        release_tools.main(["bump"])
    assert [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")] == before


def test_bump_preserves_history_line_endings(bump_repo) -> None:
    repo, _ = bump_repo
    history = repo / "docs" / "HISTORY.md"
    history.write_bytes(b"# Change Log\r\n\r\n## 1.2.9\r\n\r\nExisting notes\r\n")
    release_tools.main(["bump"])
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

    monkeypatch.setattr(release_tools.subprocess, "run", failing_uv)
    with pytest.raises(SystemExit, match="lock failure.*Check the project file before retrying"):
        release_tools.main(["bump"])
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
        release_tools.main(["bump"])
    assert [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")] == before


def test_bump_and_test_modes_cannot_be_combined(bump_repo) -> None:
    repo, _ = bump_repo
    before = [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")]
    with pytest.raises(SystemExit) as exc:
        release_tools.main(["bump", "--test"])
    assert exc.value.code == 2
    assert [(repo / path).read_bytes() for path in ("pyproject.toml", "uv.lock", "docs/HISTORY.md")] == before


@pytest.mark.parametrize("tag_type", ["missing", "lightweight", "annotated"])
def test_create_draft_release(release_repo, monkeypatch: pytest.MonkeyPatch, tag_type: str) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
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
    monkeypatch.setattr(release_tools.requests, "post", post)

    assert release_tools.create_draft_release("1.1.0", "Release notes", commit, release_tools.github_token()) == "https://github.com/AppDaemon/appdaemon/releases/1"
    post.assert_called_once_with(
        f"{release_tools.API_URL}/releases",
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Authorization": "Bearer test-token"},
        json={"tag_name": "1.1.0", "target_commitish": commit, "name": "1.1.0", "body": "Release notes", "draft": True},
        timeout=30,
        allow_redirects=False,
    )


@pytest.mark.parametrize("local_master", ["normal", "missing", "diverged"])
def test_main_creates_draft_from_generated_notes(release_repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, local_master: str) -> None:
    repo, remote, git = release_repo
    (repo / "docs").mkdir()
    (repo / "docs" / "HISTORY.md").write_text("## 1.1.0\n\nNew feature\n\n## 1.0.0\n\nOld release\n", encoding="utf-8")
    git("add", "docs/HISTORY.md")
    git("commit", "-m", "history")
    git("tag", "1.0.0", "master")
    git("push", "origin", "dev", "--tags")
    commit = git("rev-parse", "HEAD")
    if local_master == "missing":
        git("branch", "-D", "master")
    elif local_master == "diverged":
        git("switch", "master")
        git("commit", "--allow-empty", "-m", "local master commit")
        git("switch", "dev")
    master_before = git("branch", "--list", "--format=%(objectname)", "master")
    remote_master_before = git("ls-remote", "--heads", "origin", "master")
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(release_tools, "__version__", "1.1.0")
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    monkeypatch.setattr(release_tools, "associated_pull_requests", lambda session, sha, *, require_commit=False: [])
    response = Mock(status_code=201)
    response.json.return_value = {"draft": True, "tag_name": "1.1.0", "html_url": "https://github.com/AppDaemon/appdaemon/releases/1"}
    post = Mock(return_value=response)
    monkeypatch.setattr(release_tools.requests, "post", post)

    release_tools.main(["draft"])

    payload = post.call_args.kwargs["json"]
    assert payload["draft"] is True
    assert payload["tag_name"] == "1.1.0"
    assert payload["target_commitish"] == commit
    assert payload["body"] == "## 1.1.0\n\nNew feature\n\n## Merged pull requests\n\nNone\n\n## Package Updates\n\nNone\n\n## Direct commits\n\n- Alice: 2 commits"
    output = capsys.readouterr().out
    assert "Draft release created: https://github.com/AppDaemon/appdaemon/releases/1" in output
    assert git("branch", "--show-current") == "dev"
    assert git("branch", "--list", "--format=%(objectname)", "master") == master_before
    assert git("ls-remote", "--heads", "origin", "master") == remote_master_before


def test_main_reports_draft_creation_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release_tools, "github_token", lambda: "test-token")
    monkeypatch.setattr(release_tools, "generate_release_text", lambda *args, **kwargs: ("Release notes", "commit"))
    monkeypatch.setattr(release_tools, "create_draft_release", Mock(side_effect=requests.HTTPError("GitHub validation failed")))
    with pytest.raises(SystemExit, match="Unable to create draft release: GitHub validation failed"):
        release_tools.main(["draft"])


def test_create_draft_rejects_tag_on_different_commit(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    git("tag", "-a", "1.1.0", "master", "-m", "old release")
    git("push", "origin", "1.1.0")
    post = Mock()
    monkeypatch.setattr(release_tools.requests, "post", post)
    with pytest.raises(ValueError, match="already points to a different commit"):
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")
    post.assert_not_called()


def test_create_draft_rejects_changed_dev(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    post = Mock()
    monkeypatch.setattr(release_tools.requests, "post", post)
    with pytest.raises(ValueError, match="dev changed"):
        release_tools.create_draft_release("1.1.0", "Release notes", "old-commit", "test-token")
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
    monkeypatch.setattr(release_tools, "__version__", "1.1.0")
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    guard = Mock(side_effect=AssertionError("branch checks must be skipped"))
    monkeypatch.setattr(release_tools, "validate_release_state", guard)

    def associated_pull_requests(session, sha, *, require_commit=False):
        assert not require_commit
        return []

    monkeypatch.setattr(release_tools, "associated_pull_requests", associated_pull_requests)
    original_git = release_tools.git

    def read_only_git(*args: str, timeout: float | None = None) -> str:
        assert args[0] in {"rev-parse", "merge-base", "log"}
        return original_git(*args, timeout=timeout)

    monkeypatch.setattr(release_tools, "git", read_only_git)
    post = Mock(side_effect=AssertionError("test mode must not create a release"))
    monkeypatch.setattr(release_tools.requests, "post", post)

    release_tools.main(["draft", "--test"])

    guard.assert_not_called()
    post.assert_not_called()
    assert "Test release" in capsys.readouterr().out
    assert git("branch", "--show-current") == "testing"
    assert git("rev-parse", "HEAD") == commit
    assert git("status", "--porcelain") == "M tracked"
    assert git("ls-remote", "--heads", "origin", "master").split()[0] == git("rev-parse", "master")


def test_commands_and_draft_test_mode_are_in_help(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        release_tools.main(["--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert all(command in help_text for command in ("draft", "status", "bump"))
    with pytest.raises(SystemExit) as exc:
        release_tools.main(["draft", "--help"])
    assert exc.value.code == 0
    assert "--test" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        release_tools.main(["draft", "--skip-branch-checks"])
    assert exc.value.code == 2


def test_create_draft_requires_same_github_dev(release_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, git = release_repo
    other_remote = tmp_path / "other.git"
    subprocess.run(["git", "init", "--bare", str(other_remote)], check=True, capture_output=True)
    git("push", str(other_remote), "master:master", "master:dev")
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(other_remote))
    post = Mock()
    monkeypatch.setattr(release_tools.requests, "post", post)
    with pytest.raises(ValueError, match="GitHub's dev branch does not match"):
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")
    post.assert_not_called()


@pytest.mark.parametrize("status", [403, 404])
def test_create_draft_explains_permissions(release_repo, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(release_tools.requests, "post", Mock(return_value=Mock(status_code=status)))
    with pytest.raises(requests.HTTPError, match="Contents read and write"):
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_create_draft_reports_invalid_token(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    monkeypatch.setattr(release_tools.requests, "post", Mock(return_value=Mock(status_code=401)))
    with pytest.raises(requests.HTTPError, match="GitHub rejected the token.*HTTP 401") as exc:
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "sensitive-test-token")
    assert "sensitive-test-token" not in str(exc.value)


def test_create_draft_reports_github_validation_details(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    response = Mock(status_code=422)
    response.json.return_value = {
        "message": "Validation Failed",
        "errors": [
            {"resource": "Release", "field": "target_commitish", "code": "invalid", "message": "The commit does not exist"},
            "Another validation error",
        ],
    }
    monkeypatch.setattr(release_tools.requests, "post", Mock(return_value=response))
    with pytest.raises(requests.HTTPError) as exc:
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")
    assert "HTTP 422" in str(exc.value)
    assert "target_commitish: invalid: The commit does not exist" in str(exc.value)
    assert "Another validation error" in str(exc.value)


def test_create_draft_reports_non_json_validation_error(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    response = Mock(status_code=422)
    response.json.side_effect = requests.exceptions.JSONDecodeError("Invalid JSON", "", 0)
    monkeypatch.setattr(release_tools.requests, "post", Mock(return_value=response))
    with pytest.raises(requests.HTTPError, match="422.*without JSON validation details"):
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_create_draft_reports_uncertain_network_failure(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(release_tools.requests, "post", Mock(side_effect=requests.Timeout()))
    with pytest.raises(requests.RequestException, match="may have created the draft"):
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_create_draft_rejects_invalid_success_response(release_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    _, remote, git = release_repo
    monkeypatch.setattr(release_tools, "REPOSITORY_URL", str(remote))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    response = Mock(status_code=201)
    response.json.return_value = {"draft": False, "tag_name": "1.1.0"}
    monkeypatch.setattr(release_tools.requests, "post", Mock(return_value=response))
    with pytest.raises(ValueError, match="check whether the draft was created"):
        release_tools.create_draft_release("1.1.0", "Release notes", git("rev-parse", "HEAD"), "test-token")


def test_missing_token_prints_instructions_before_masked_prompt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(release_tools.sys.stdin, "isatty", lambda: True)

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

    monkeypatch.setattr(release_tools.getpass, "getpass", prompt)
    assert release_tools.github_token() == "test-token"
    assert "test-token" not in capsys.readouterr().out


@pytest.mark.parametrize("value", ["", "   "])
def test_empty_token_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(release_tools.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(release_tools.getpass, "getpass", lambda prompt: value)
    with pytest.raises(ValueError, match="token cannot be empty"):
        release_tools.github_token()


def test_missing_token_without_terminal_exits(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(release_tools.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit, match="No interactive terminal"):
        release_tools.main(["draft"])
    assert "https://github.com/settings/personal-access-tokens/new" in capsys.readouterr().out


def test_token_prompt_refuses_echoing_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(release_tools.sys.stdin, "isatty", lambda: True)

    def insecure_prompt(message):
        warnings.warn("Cannot disable echo", release_tools.getpass.GetPassWarning)
        return "test-token"

    monkeypatch.setattr(release_tools.getpass, "getpass", insecure_prompt)
    with pytest.raises(ValueError, match="Unable to read the token securely"):
        release_tools.github_token()


def test_environment_token_skips_prompt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-token")
    prompt = Mock()
    monkeypatch.setattr(release_tools.getpass, "getpass", prompt)
    assert release_tools.github_token() == "test-token"
    prompt.assert_not_called()
    assert capsys.readouterr().out == ""


def test_history_version_must_match() -> None:
    with pytest.raises(ValueError, match="does not match"):
        release_tools.history_section("## 2.0.0\n\nNew\n\n## 1.0.0\n", "1.1.0")


def test_associated_pull_requests_pagination() -> None:
    first = Mock(status_code=200)
    first.json.return_value = [{"number": number} for number in range(100)]
    last = Mock(status_code=200)
    last.json.return_value = [{"number": 100}]
    session = Mock(spec=requests.Session)
    session.get.side_effect = [first, last]

    assert len(release_tools.associated_pull_requests(session, "abc")) == 101
    assert session.get.call_args.kwargs["params"]["page"] == 2


def test_github_errors_are_not_ignored() -> None:
    response = Mock(status_code=403)
    response.raise_for_status.side_effect = requests.HTTPError("forbidden")
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(requests.HTTPError, match="forbidden"):
        release_tools.associated_pull_requests(session, "abc")


def test_associated_pull_requests_reports_invalid_token() -> None:
    response = Mock(status_code=401)
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(requests.HTTPError, match="GitHub rejected the token.*HTTP 401"):
        release_tools.associated_pull_requests(session, "abc")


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
        release_tools.associated_pull_requests(session, "abc")


def test_unknown_local_commit_is_reported(capsys: pytest.CaptureFixture) -> None:
    response = Mock(status_code=422)
    response.json.return_value = {"message": "No commit found for SHA: abc"}
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    assert release_tools.associated_pull_requests(session, "abc") == []
    assert "no PR association is available" in capsys.readouterr().err


def test_unknown_release_commit_is_rejected() -> None:
    response = Mock(status_code=422)
    response.json.return_value = {"message": "No commit found for SHA: abc"}
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    with pytest.raises(ValueError, match="Push a branch containing this commit"):
        release_tools.associated_pull_requests(session, "abc", require_commit=True)
