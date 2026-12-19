"""Print release notes with ``uv run scripts/create_release.py``.

Set GH_TOKEN or GITHUB_TOKEN to a GitHub personal access token before running.
Run from a clean dev branch synchronized with origin/dev and ahead of origin/master.
"""

import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import requests

from appdaemon.version import __version__

ROOT = Path(__file__).resolve().parent.parent
API_URL = "https://api.github.com/repos/AppDaemon/appdaemon"


def history_section(history: str, version: str) -> tuple[str, str]:
    headings = list(re.finditer(r"^##[ \t]+(\S+)(?:[ \t]+[^\n]*)?[ \t]*$", history, re.MULTILINE))
    if len(headings) < 2:
        raise ValueError("History must contain the current and previous version headings.")
    if headings[0].group(1) != version:
        raise ValueError(f"Latest history version {headings[0].group(1)!r} does not match {version!r}.")
    return history[headings[0].start() : headings[1].start()].strip(), headings[1].group(1)


def git(*args: str, timeout: float | None = None) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", timeout=timeout).stdout


def validate_release_state() -> None:
    if git("branch", "--show-current").strip() != "dev":
        raise ValueError("The current branch must be dev.")
    if git("status", "--porcelain=v1", "--untracked-files=normal", "--ignore-submodules=none").strip():
        raise ValueError("The worktree must be clean, including untracked files.")

    refs = {}
    for line in git("ls-remote", "--heads", "origin", "refs/heads/dev", "refs/heads/master", timeout=30).splitlines():
        sha, ref = line.split("\t", 1)
        refs[ref] = sha
    if "refs/heads/dev" not in refs or "refs/heads/master" not in refs:
        raise ValueError("Both origin/dev and origin/master must exist.")

    if git("rev-parse", "HEAD").strip() != refs["refs/heads/dev"]:
        raise ValueError("dev must be up to date with origin/dev and have no unpushed commits.")

    master = refs["refs/heads/master"]
    try:
        git("cat-file", "-e", f"{master}^{{commit}}")
    except subprocess.CalledProcessError as exc:
        raise ValueError("The current origin/master commit is unavailable locally; run git fetch origin master.") from exc

    behind, ahead = (int(count) for count in git("rev-list", "--left-right", "--count", f"{master}...HEAD").split())
    if behind or not ahead:
        raise ValueError("dev must be ahead of origin/master and not behind it.")


def release_commits(previous_version: str) -> list[tuple[str, str, bool]]:
    tag = f"refs/tags/{previous_version}"
    git("rev-parse", "--verify", f"{tag}^{{commit}}")
    git("merge-base", "--is-ancestor", tag, "HEAD")
    output = git("log", "-z", "--format=%H%x00%aN%x00%P", f"{tag}..HEAD")
    fields = output.split("\0")
    if fields[-1] == "":
        fields.pop()
    if len(fields) % 3:
        raise ValueError("Unexpected Git log output.")
    return [(fields[i], fields[i + 1], len(fields[i + 2].split()) > 1) for i in range(0, len(fields), 3)]


def associated_pull_requests(session: requests.Session, sha: str) -> list[dict]:
    pull_requests = []
    page = 1
    while True:
        response = session.get(f"{API_URL}/commits/{sha}/pulls", params={"per_page": 100, "page": page}, timeout=30)
        if response.status_code == 422 and response.json().get("message", "").startswith("No commit found for SHA:"):
            print(f"GitHub does not know commit {sha}; no PR association is available.", file=sys.stderr)
            return []
        if response.status_code in (403, 429):
            try:
                details = response.json()
            except requests.exceptions.JSONDecodeError:
                details = {}
            message = details.get("message", "") if isinstance(details, dict) else ""
            if response.status_code == 429 or response.headers.get("X-RateLimit-Remaining") == "0" or "rate limit" in message.lower():
                raise requests.HTTPError(
                    "GitHub API rate limit exceeded. Set GH_TOKEN or GITHUB_TOKEN, or wait for the limit to reset.",
                    response=response,
                )
        response.raise_for_status()
        batch = response.json()
        if not isinstance(batch, list):
            raise ValueError(f"Unexpected GitHub response for commit {sha}.")
        pull_requests.extend(batch)
        if len(batch) < 100:
            return pull_requests
        page += 1


def generate_release_text(version: str) -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ValueError("Set GH_TOKEN or GITHUB_TOKEN. Generate a token at https://github.com/settings/personal-access-tokens/new")
    if version == "unknown":
        raise ValueError("Unable to determine the AppDaemon version.")
    validate_release_state()
    section, previous_version = history_section((ROOT / "docs" / "HISTORY.md").read_text(encoding="utf-8"), version)
    commits = release_commits(previous_version)
    commit_ids = {sha for sha, _, _ in commits}
    associations = {}
    pull_requests = {}
    with requests.Session() as session:
        session.headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        session.headers["Authorization"] = f"Bearer {token}"
        for sha, _, _ in commits:
            matched = [pr for pr in associated_pull_requests(session, sha) if pr["merged_at"] is not None and pr["merge_commit_sha"] in commit_ids]
            associations[sha] = matched
            for pr in matched:
                pull_requests[pr["number"]] = pr

    direct_authors = Counter(author for sha, author, is_merge in commits if not is_merge and not associations[sha])
    pr_lines = [
        f"- [#{pr['number']}]({pr['html_url']}) {pr['title']} (@{pr['user']['login']})"
        for pr in sorted(pull_requests.values(), key=lambda item: item["number"])
        if pr["user"]["login"].casefold() not in {"dependabot[bot]", "dependabot-preview[bot]"}
    ]
    author_lines = [f"- {author}: {count} {'commit' if count == 1 else 'commits'}" for author, count in sorted(direct_authors.items(), key=lambda item: (-item[1], item[0].casefold()))]
    return f"{section}\n\n## Merged pull requests\n\n" + ("\n".join(pr_lines) if pr_lines else "None") + "\n\n## Direct commits\n\n" + ("\n".join(author_lines) if author_lines else "None")


def main():
    try:
        print(generate_release_text(__version__))
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Git failed: {exc.stderr.strip() or exc}") from exc
    except (OSError, ValueError, subprocess.TimeoutExpired, requests.RequestException) as exc:
        raise SystemExit(f"Unable to generate release notes: {exc}") from exc


if __name__ == "__main__":
    main()
