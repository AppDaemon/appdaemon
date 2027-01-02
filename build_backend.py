"""PEP 517 adapter: build offline HTML before delegating wheel creation to uv_build."""

import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import uuid
from importlib.metadata import distribution
from pathlib import Path

import uv_build


def _project():
    with Path("pyproject.toml").open("rb") as source:
        return tomllib.load(source)


def get_requires_for_build_wheel(config_settings=None):
    project = _project()
    return project["project"]["dependencies"] + project["dependency-groups"]["doc-build"]


def build_sdist(sdist_directory, config_settings=None):
    filename = uv_build.build_sdist(sdist_directory, config_settings)
    archive = Path(sdist_directory) / filename
    try:
        expected = set(Path("docs/sources.txt").read_text(encoding="utf-8").splitlines()) | {"sources.txt"}
        with tarfile.open(archive, "r:gz") as source:
            if any("/appdaemon/_docs/" in member.name for member in source.getmembers()):
                raise RuntimeError("Generated appdaemon/_docs must not exist in source distributions")
            actual = {name.split("/docs/", 1)[1] for member in source.getmembers() if member.isfile() and "/docs/" in (name := member.name)}
        if actual != expected:
            raise RuntimeError(f"Documentation sources differ from docs/sources.txt: {sorted(actual ^ expected)}")
    except Exception:
        archive.unlink(missing_ok=True)
        raise
    return filename


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    return uv_build.build_editable(wheel_directory, config_settings, metadata_directory)


def _include_asset_licenses(root, html):
    destination = html / "_licenses"
    shutil.copytree(root / "docs" / "third_party_licenses", destination)
    shutil.copyfile(root / "LICENSE.md", destination / "Apache-2.0.md")
    for package in ("sphinx", "sphinx-rtd-theme", "sphinx-copybutton", "pygments", "snowballstemmer", "docutils"):
        dist = distribution(package)
        included = 0
        for item in dist.files or ():
            parts = item.parts
            if len(parts) < 2 or not parts[0].endswith(".dist-info"):
                continue
            if parts[1] != "licenses" and item.name.upper() not in {"LICENSE", "LICENSE.RST", "COPYING", "COPYING.RST", "AUTHORS"}:
                continue
            source = dist.locate_file(item)
            if source.is_file():
                target = destination / package / Path(*parts[1:])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                included += 1
        if not included:
            raise RuntimeError(f"No license notice found for documentation asset package {package}")
    if not (destination / "docutils" / "licenses" / "licenses" / "gpl-3-0.txt").is_file():
        raise RuntimeError("The GPL version 3 license for the bundled OpenShot stylesheet is missing")


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    wheel_directory = Path(wheel_directory).resolve()
    metadata_directory = str(Path(metadata_directory).resolve()) if metadata_directory else None
    workspace = wheel_directory / f".appdaemon-docs-{uuid.uuid4().hex}"
    workspace.mkdir()
    try:
        archive = workspace / build_sdist(str(workspace), config_settings)
        with tarfile.open(archive, "r:gz") as source:
            for member in source.getmembers():
                target = (workspace / member.name).resolve()
                if not target.is_relative_to(workspace.resolve()) or not (member.isfile() or member.isdir()):
                    raise RuntimeError(f"Unsafe source distribution member: {member.name}")
            source.extractall(workspace)
        roots = [path for path in workspace.iterdir() if path.is_dir()]
        if len(roots) != 1:
            raise RuntimeError("Unexpected source distribution layout")
        root = roots[0]
        with (root / "pyproject.toml").open("rb") as source:
            release = tomllib.load(source)["project"]["version"]
        html = root / "appdaemon" / "_docs"
        environment = os.environ.copy()
        environment["APPDAEMON_OFFLINE_DOCS"] = "1"
        environment.setdefault("SOURCE_DATE_EPOCH", "0")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "sphinx",
                "-q",
                "-E",
                "-W",
                "--keep-going",
                "-t",
                "distribution_docs",
                "-b",
                "html",
                "-d",
                str(workspace / "doctrees"),
                "-D",
                f"release={release}",
                "-D",
                f"version={release}",
                str(root / "docs"),
                str(html),
            ],
            cwd=root / "docs",
            env=environment,
            check=True,
        )
        for name in (".buildinfo", "objects.inv"):
            (html / name).unlink(missing_ok=True)
        if not (html / "index.html").is_file():
            raise RuntimeError("Sphinx did not produce the documentation index")
        _include_asset_licenses(root, html)
        (html / "DOCUMENTATION_VERSION").write_text(release + "\n", encoding="utf-8")
        previous = Path.cwd()
        try:
            os.chdir(root)
            return uv_build.build_wheel(str(wheel_directory), config_settings, metadata_directory)
        finally:
            os.chdir(previous)
    finally:
        shutil.rmtree(workspace)
