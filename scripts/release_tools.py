"""Manage releases with ``uv run scripts/release_tools.py <verb>``.

Use ``draft`` to create a draft GitHub release from a clean dev branch synchronized
with origin/dev and ahead of origin/master. Provide a token with repository Contents
read and write access when prompted, or set GH_TOKEN or GITHUB_TOKEN. Use ``draft --test``
to print release notes without creating a release or modifying Git. Release notes list
merged Dependabot package updates separately from other pull requests.
Use ``bump`` on dev to update local master from origin, increment the patch version, and prepare the change log.
Use ``status`` to compare the latest published versions across GitHub, Docker Hub, PyPI, and Read the Docs.
Status selects the highest three-part version tag (including prereleases), ignores aliases such as
``dev`` and ``latest``, and only includes active, built documentation versions. PyPI reports its
own latest version. Each service is queried independently; any failure results in a nonzero exit.
Versions that differ from the GitHub tag are marked as mismatches and shown in red on a terminal.
"""

import argparse
import getpass
import os
import re
import subprocess
import sys
import tomllib
import warnings
from collections import Counter
from pathlib import Path

import requests

from appdaemon.version import __version__

ROOT = Path(__file__).resolve().parent.parent
API_URL = "https://api.github.com/repos/AppDaemon/appdaemon"
REPOSITORY_URL = "https://github.com/AppDaemon/appdaemon.git"
DOCKER_TAGS_URL = "https://hub.docker.com/v2/repositories/acockburn/appdaemon/tags"
PYPI_URL = "https://pypi.org/pypi/appdaemon/json"
DOCS_VERSIONS_URL = "https://readthedocs.org/api/v3/projects/appdaemon/versions/"


def published_version(names: list[str], source: str) -> str:
    versions = []
    for name in names:
        match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)\.([0-9]+)(?:(a|b|rc)([0-9]+))?", name)
        if match:
            major, minor, patch, prerelease, number = match.groups()
            rank = {None: 3, "a": 0, "b": 1, "rc": 2}[prerelease]
            versions.append(((int(major), int(minor), int(patch), rank, int(number or 0)), name))
    if not versions:
        raise ValueError(f"No published version tags found on {source}.")
    return max(versions)[1]


def paged_results(url: str, *, source: str, results_key: str | None = None, offset: bool = False) -> list[dict]:
    results = []
    page = 1
    while True:
        params = {"limit": 100, "offset": (page - 1) * 100} if offset else {"page": page, "page_size" if results_key else "per_page": 100}
        response = requests.get(url, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()
        batch = data.get(results_key) if results_key and isinstance(data, dict) else data if not results_key else None
        if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
            raise ValueError(f"Unexpected response from {source}.")
        results.extend(batch)
        if len(batch) < 100:
            return results
        page += 1


def release_status() -> None:
    def github_version() -> str:
        tags = paged_results(f"{API_URL}/tags", source="GitHub")
        return published_version([tag["name"] for tag in tags if isinstance(tag.get("name"), str)], "GitHub")

    def docker_version() -> str:
        tags = paged_results(DOCKER_TAGS_URL, source="Docker Hub", results_key="results")
        return published_version([tag["name"] for tag in tags if isinstance(tag.get("name"), str)], "Docker Hub")

    def pypi_version() -> str:
        response = requests.get(PYPI_URL, timeout=30)
        response.raise_for_status()
        data = response.json()
        info = data.get("info") if isinstance(data, dict) else None
        version = info.get("version") if isinstance(info, dict) else None
        if not isinstance(version, str) or not version:
            raise ValueError("Unexpected response from PyPI.")
        return version

    def docs_version() -> str:
        versions = paged_results(DOCS_VERSIONS_URL, source="Read the Docs", results_key="results", offset=True)
        names = []
        for version in versions:
            if version.get("type") == "tag" and version.get("active") is True and version.get("built") is True:
                if isinstance(version.get("slug"), str):
                    names.append(version["slug"])
                aliases = version.get("aliases", [])
                if not isinstance(aliases, list) or not all(isinstance(alias, dict) for alias in aliases):
                    raise ValueError("Unexpected response from Read the Docs.")
                names.extend(alias["slug"] for alias in aliases if alias.get("active") is True and alias.get("built") is True and isinstance(alias.get("slug"), str))
        return published_version(names, "Read the Docs")

    failures = []
    canonical_version = None
    for name, get_version in (
        ("GitHub tag", github_version),
        ("Docker Hub tag", docker_version),
        ("PyPI version", pypi_version),
        ("Read the Docs version", docs_version),
    ):
        try:
            version = get_version()
            if name == "GitHub tag":
                canonical_version = version
            elif canonical_version is None:
                version += " (comparison unavailable)"
            elif version.removeprefix("v") != canonical_version.removeprefix("v"):
                version += " (does not match GitHub)"
                if sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
                    version = f"\033[31m{version}\033[0m"
            print(f"{name}: {version}")
        except (requests.RequestException, ValueError) as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            failures.append(name)
    if failures:
        raise ValueError(f"Unable to retrieve status for {', '.join(failures)}.")


def github_token() -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token

    print(
        "Create a fine-grained token: https://github.com/settings/personal-access-tokens/new\n"
        "1. Set Resource owner to AppDaemon.\n"
        "2. Under Repository access, select Only select repositories, then appdaemon.\n"
        "3. Under Repository permissions, find Contents and select Read and write in its access dropdown.\n"
        "   You can use Ctrl+F to find Contents.\n"
        "4. Generate the token and enter it below. Do not paste it into chat.\n"
        "GitHub may also require Workflows write access if the release includes workflow changes.",
        flush=True,
    )
    if not sys.stdin.isatty():
        raise ValueError("No interactive terminal is available; set GH_TOKEN or GITHUB_TOKEN.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("GitHub token: ")
    except (EOFError, getpass.GetPassWarning) as exc:
        raise ValueError("Unable to read the token securely; set GH_TOKEN or GITHUB_TOKEN.") from exc
    if not token.strip():
        raise ValueError("GitHub token cannot be empty.")
    return token


def history_section(history: str, version: str) -> tuple[str, str]:
    headings = list(re.finditer(r"^##[ \t]+(\S+)(?:[ \t]+[^\n]*)?[ \t]*$", history, re.MULTILINE))
    if len(headings) < 2:
        raise ValueError("History must contain the current and previous version headings.")
    if headings[0].group(1) != version:
        raise ValueError(f"Latest history version {headings[0].group(1)!r} does not match {version!r}.")
    return history[headings[0].start() : headings[1].start()].strip(), headings[1].group(1)


def git(*args: str, timeout: float | None = None) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", timeout=timeout).stdout


def bump_version() -> str:
    if git("branch", "--show-current").strip() != "dev":
        raise ValueError("The current branch must be dev.")

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8")).get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        raise ValueError("Project version must be a three-part numeric version.")
    major, minor, patch = version.split(".")
    next_version = f"{major}.{minor}.{int(patch) + 1}"

    history_path = ROOT / "docs" / "HISTORY.md"
    history = history_path.read_bytes().decode("utf-8")
    heading = re.search(r"^##[ \t]+(\S+)(?:[ \t]+[^\r\n]*)?[ \t]*\r?$", history, re.MULTILINE)
    if heading is None or heading.group(1) != version:
        raise ValueError(f"Latest history version must match project version {version}.")
    newline = "\r\n" if "\r\n" in history else "\n"
    section = newline.join([f"## {next_version}", "", "**Features**", "", "**Fixes**", "", "**Breaking Changes**", "", "**Changes in Behavior**", "", ""])
    updated_history = history[: heading.start()] + section + history[heading.start() :]

    lock_path = ROOT / "uv.lock"
    lock = lock_path.read_bytes().decode("utf-8")
    lock_entries = list(re.finditer(r'(?m)^\[\[package\]\]\r?\nname = "appdaemon"\r?\nversion = "([^"\r\n]+)"\r?\nsource = \{ (?:editable|virtual) = "\." \}\r?$', lock))
    if len(lock_entries) != 1 or lock_entries[0].group(1) != version:
        raise ValueError(f"uv.lock must contain exactly one local appdaemon package at version {version}.")
    lock_entry = lock_entries[0]
    updated_lock = lock[: lock_entry.start(1)] + next_version + lock[lock_entry.end(1) :]

    git("fetch", "origin", "master:master")

    env = os.environ.copy()
    env.pop("UV_LOCKED", None)
    env.pop("UV_FROZEN", None)
    env.pop("UV_NO_SYNC", None)
    try:
        subprocess.run(["uv", "version", next_version, "--frozen", "--offline"], cwd=ROOT, env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc)
        raise ValueError(f"Unable to update the project version: {detail}. Check the project file before retrying.") from exc
    try:
        if lock_path.read_bytes() != lock.encode("utf-8"):
            raise ValueError("uv.lock changed during the bump. The project version was updated; check both files before retrying.")
        lock_path.write_bytes(updated_lock.encode("utf-8"))
    except OSError as exc:
        raise ValueError("The project version was updated, but uv.lock could not be written. Check both files before retrying.") from exc
    try:
        if history_path.read_bytes() != history.encode("utf-8"):
            raise ValueError("History changed during the bump. The project version and lockfile were updated; check all three files before retrying.")
        history_path.write_bytes(updated_history.encode("utf-8"))
    except OSError as exc:
        raise ValueError("Project version and lockfile were updated, but history could not be written. Check all three files before retrying.") from exc
    return next_version


def validate_release_state() -> str:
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

    head = git("rev-parse", "HEAD").strip()
    if head != refs["refs/heads/dev"]:
        raise ValueError("dev must be up to date with origin/dev and have no unpushed commits.")

    master = refs["refs/heads/master"]
    try:
        git("cat-file", "-e", f"{master}^{{commit}}")
    except subprocess.CalledProcessError as exc:
        raise ValueError("The current origin/master commit is unavailable locally; run git fetch origin master.") from exc

    behind, ahead = (int(count) for count in git("rev-list", "--left-right", "--count", f"{master}...HEAD").split())
    if behind or not ahead:
        raise ValueError("dev must be ahead of origin/master and not behind it.")
    return head


def release_commits(previous_version: str, release_commit: str) -> list[tuple[str, str, bool]]:
    tag = f"refs/tags/{previous_version}"
    git("rev-parse", "--verify", f"{tag}^{{commit}}")
    git("merge-base", "--is-ancestor", tag, release_commit)
    output = git("log", "-z", "--format=%H%x00%aN%x00%P", f"{tag}..{release_commit}")
    fields = output.split("\0")
    if fields[-1] == "":
        fields.pop()
    if len(fields) % 3:
        raise ValueError("Unexpected Git log output.")
    return [(fields[i], fields[i + 1], len(fields[i + 2].split()) > 1) for i in range(0, len(fields), 3)]


def check_github_authentication(response: requests.Response) -> None:
    if response.status_code == 401:
        raise requests.HTTPError(
            "GitHub rejected the token (HTTP 401). Check that it is valid, unexpired, and not revoked. If GH_TOKEN or GITHUB_TOKEN is set, the script uses it instead of prompting.",
            response=response,
        )


def associated_pull_requests(session: requests.Session, sha: str, *, require_commit: bool = False) -> list[dict]:
    pull_requests = []
    page = 1
    while True:
        response = session.get(f"{API_URL}/commits/{sha}/pulls", params={"per_page": 100, "page": page}, timeout=30)
        check_github_authentication(response)
        if response.status_code == 422 and response.json().get("message", "").startswith("No commit found for SHA:"):
            if require_commit:
                raise ValueError(f"GitHub cannot find release commit {sha}. Push a branch containing this commit to AppDaemon/appdaemon before retrying.")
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


def package_update(title: str) -> str:
    match = re.fullmatch(
        r"(?:[a-z][\w-]*(?:\([^)]*\))?!?:\s*)?"
        r"(?:bump|update)\s+(\S+)(?:\s+requirement)?\s+from\s+(.+?)\s+to\s+(.+?)(?:\s+in\s+\S+)?",
        title,
        re.IGNORECASE,
    )
    if not match:
        raise ValueError(f"Unable to extract a package update from Dependabot title: {title!r}")
    package, old_version, new_version = match.groups()
    return f"- {package}: {old_version} -> {new_version}"


def generate_release_text(version: str, token: str, *, test_mode: bool = False) -> tuple[str, str]:
    if version == "unknown":
        raise ValueError("Unable to determine the AppDaemon version.")
    release_commit = git("rev-parse", "HEAD").strip() if test_mode else validate_release_state()
    section, previous_version = history_section((ROOT / "docs" / "HISTORY.md").read_text(encoding="utf-8"), version)
    commits = release_commits(previous_version, release_commit)
    commit_ids = {sha for sha, _, _ in commits}
    associations = {}
    pull_requests = {}
    with requests.Session() as session:
        session.headers.update({"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        session.headers["Authorization"] = f"Bearer {token}"
        for sha, _, _ in commits:
            matched = [
                pr
                for pr in associated_pull_requests(session, sha, require_commit=not test_mode and sha == release_commit)
                if pr["merged_at"] is not None and pr["merge_commit_sha"] in commit_ids
            ]
            associations[sha] = matched
            for pr in matched:
                pull_requests[pr["number"]] = pr

    direct_authors = Counter(author for sha, author, is_merge in commits if not is_merge and not associations[sha])
    pr_lines = []
    package_lines = []
    for pr in sorted(pull_requests.values(), key=lambda item: item["number"]):
        if pr["user"]["login"].casefold() in {"dependabot[bot]", "dependabot-preview[bot]"}:
            package_lines.append(package_update(pr["title"]))
        else:
            pr_lines.append(f"- [#{pr['number']}]({pr['html_url']}) {pr['title']} (@{pr['user']['login']})")
    author_lines = [f"- {author}: {count} {'commit' if count == 1 else 'commits'}" for author, count in sorted(direct_authors.items(), key=lambda item: (-item[1], item[0].casefold()))]
    notes = (
        f"{section}\n\n## Merged pull requests\n\n" + ("\n".join(pr_lines) if pr_lines else "None")
        + "\n\n## Package Updates\n\n" + ("\n".join(package_lines) if package_lines else "None")
        + "\n\n## Direct commits\n\n" + ("\n".join(author_lines) if author_lines else "None")
    )
    return notes, release_commit


def create_draft_release(version: str, notes: str, release_commit: str, token: str) -> str:
    current_commit = validate_release_state()
    if current_commit != release_commit:
        raise ValueError("dev changed while generating release notes; run the script again.")

    tag = f"refs/tags/{version}"
    git("check-ref-format", tag)
    refs = {}
    patterns = [tag, f"{tag}^{{}}", "refs/heads/dev", "refs/heads/master"]
    for line in git("ls-remote", REPOSITORY_URL, *patterns, timeout=30).splitlines():
        sha, ref = line.split("\t", 1)
        refs[ref] = sha
    if refs.get("refs/heads/dev") != release_commit:
        raise ValueError("GitHub's dev branch does not match the verified release commit.")
    master = refs.get("refs/heads/master")
    if not master:
        raise ValueError("GitHub's master branch was not found.")
    try:
        behind, ahead = (int(count) for count in git("rev-list", "--left-right", "--count", f"{master}...{release_commit}").split())
    except subprocess.CalledProcessError as exc:
        raise ValueError("Unable to compare GitHub's master branch; fetch it and try again.") from exc
    if behind or not ahead:
        raise ValueError("dev must be ahead of GitHub's master branch and not behind it.")
    if tag in refs and refs.get(f"{tag}^{{}}", refs[tag]) != release_commit:
        raise ValueError(f"GitHub tag {version} already points to a different commit.")

    try:
        response = requests.post(
            f"{API_URL}/releases",
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Authorization": f"Bearer {token}"},
            json={"tag_name": version, "target_commitish": release_commit, "name": version, "body": notes, "draft": True},
            timeout=30,
            allow_redirects=False,
        )
    except (requests.Timeout, requests.ConnectionError) as exc:
        raise requests.RequestException("GitHub may have created the draft; check GitHub before retrying.") from exc
    check_github_authentication(response)
    if response.status_code in (403, 404):
        raise requests.HTTPError(
            f"GitHub returned {response.status_code}. Check repository access and token permissions: Contents read and write is required; Workflows write may also be required.",
            response=response,
        )
    if response.status_code >= 500:
        raise requests.HTTPError(f"GitHub returned {response.status_code}; the draft may have been created. Check GitHub before retrying.", response=response)
    if response.status_code == 422:
        try:
            data = response.json()
        except requests.exceptions.JSONDecodeError as exc:
            raise requests.HTTPError("GitHub rejected the draft release (HTTP 422) without JSON validation details.", response=response) from exc
        details = []
        if isinstance(data, dict):
            if isinstance(data.get("message"), str):
                details.append(data["message"])
            if isinstance(data.get("errors"), list):
                for error in data["errors"]:
                    if isinstance(error, str):
                        details.append(error)
                    elif isinstance(error, dict):
                        fields = [str(error[key]) for key in ("resource", "field", "code", "message") if error.get(key)]
                        if fields:
                            details.append(": ".join(fields))
        raise requests.HTTPError(f"GitHub rejected the draft release (HTTP 422): {'; '.join(details) or 'No validation details provided.'}", response=response)
    response.raise_for_status()
    if response.status_code != 201:
        raise ValueError(f"Unexpected GitHub status {response.status_code}; check whether the draft was created before retrying.")
    try:
        result = response.json()
    except requests.exceptions.JSONDecodeError as exc:
        raise ValueError("Invalid GitHub response; check whether the draft was created before retrying.") from exc
    if not isinstance(result, dict) or result.get("draft") is not True or result.get("tag_name") != version or not isinstance(result.get("html_url"), str):
        raise ValueError("Unexpected GitHub response; check whether the draft was created before retrying.")
    return result["html_url"]


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    draft = commands.add_parser("draft", help="Create a draft GitHub release.")
    draft.add_argument("--test", action="store_true", help="Print release notes without creating a release or modifying Git.")
    commands.add_parser("bump", help="Fetch origin/master into local master, increment the patch version, and add an empty history section.")
    commands.add_parser("status", help="Show the latest published versions across release services.")
    args = parser.parse_args(argv)
    phase = "generate release notes"
    try:
        if args.command == "status":
            phase = "retrieve release status"
            release_status()
            return
        if args.command == "bump":
            phase = "bump version"
            print(f"Version bumped to {bump_version()}.")
            return
        token = github_token()
        notes, release_commit = generate_release_text(__version__, token, test_mode=args.test)
        print(notes)
        if args.test:
            return
        phase = "create draft release"
        url = create_draft_release(__version__, notes, release_commit, token)
        print(f"\nDraft release created: {url}", flush=True)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Unable to {phase}: Git failed: {exc.stderr.strip() or exc}") from exc
    except (OSError, ValueError, subprocess.TimeoutExpired, requests.RequestException) as exc:
        raise SystemExit(f"Unable to {phase}: {exc}") from exc


if __name__ == "__main__":
    main()
