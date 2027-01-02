"""Exercise both PEP 517 wheel paths using the cached build requirements."""

import hashlib
import os
import re
import subprocess
import tarfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import tomllib

ROOT = Path(__file__).resolve().parents[2]


class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.external = []

    def handle_starttag(self, tag, attributes):
        if tag in {"script", "link", "img", "iframe", "source", "video", "audio"}:
            for name, value in attributes:
                if name in {"src", "href"} and value:
                    parsed = urlsplit(value)
                    if parsed.scheme in {"http", "https"} or parsed.netloc:
                        self.external.append(value)


def build(constraints, *args):
    env = {**os.environ, "SOURCE_DATE_EPOCH": "0"}
    return subprocess.run(
        ["uv", "build", "--offline", "--build-constraints", str(constraints), *map(str, args)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


def test_sdist_and_direct_wheels_contain_identical_offline_docs(tmp_path):
    direct, source, derived = (tmp_path / name for name in ("direct", "source", "derived"))
    constraints = tmp_path / "constraints.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--offline",
            "--locked",
            "--no-default-groups",
            "--group",
            "doc-build",
            "--no-emit-project",
            "--no-hashes",
            "--no-annotate",
            "--no-header",
            "--output-file",
            str(constraints),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    with (ROOT / "pyproject.toml").open("rb") as project_file:
        backend_requirement = tomllib.load(project_file)["build-system"]["requires"][0].replace("_", "-")
    assert backend_requirement in constraints.read_text()
    incompatible = tmp_path / "incompatible.txt"
    incompatible.write_text(constraints.read_text().replace(backend_requirement, "uv-build==0.0"))
    rejected = subprocess.run(
        ["uv", "build", "--offline", "--wheel", "--build-constraints", str(incompatible), "--out-dir", str(tmp_path / "rejected")],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert rejected.returncode != 0
    assert "uv-build" in rejected.stderr
    build(constraints, "--wheel", "--out-dir", direct)
    build(constraints, "--sdist", "--out-dir", source)
    archive = next(source.glob("*.tar.gz"))
    build(constraints, "--wheel", archive, "--out-dir", derived)
    with tarfile.open(archive, "r:gz") as sdist:
        names = sdist.getnames()
        assert any(name.endswith("/docs/CONFIGURE.rst") for name in names)
        assert any(name.endswith("/build_backend.py") for name in names)
        sdist.extractall(tmp_path / "unpacked", filter="data")
    unpacked = next((tmp_path / "unpacked").iterdir())
    (unpacked / "docs" / "unintended.rst").write_text("not tracked")
    failed = subprocess.run(
        ["uv", "build", "--offline", "--sdist", str(unpacked), "--out-dir", str(tmp_path / "invalid")],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert failed.returncode != 0
    assert "unintended.rst" in failed.stderr

    direct_wheel, derived_wheel = next(direct.glob("*.whl")), next(derived.glob("*.whl"))
    assert hashlib.sha256(direct_wheel.read_bytes()).digest() == hashlib.sha256(derived_wheel.read_bytes()).digest()
    with zipfile.ZipFile(direct_wheel) as first, zipfile.ZipFile(derived_wheel) as second:

        def docs(wheel):
            return {name: wheel.read(name) for name in wheel.namelist() if name.startswith("appdaemon/_docs/")}

        one, two = docs(first), docs(second)
        assert {k: hashlib.sha256(v).digest() for k, v in one.items()} == {k: hashlib.sha256(v).digest() for k, v in two.items()}
        with (ROOT / "pyproject.toml").open("rb") as project_file:
            version = tomllib.load(project_file)["project"]["version"].encode()
        assert one["appdaemon/_docs/DOCUMENTATION_VERSION"].strip() == version
        configure = one["appdaemon/_docs/CONFIGURE.html"]
        for anchor in (b"authentication-modes", b"managed-configuration-editor", b"configuring-the-http-component", b"managed-stream-resource-limits"):
            assert b'id="' + anchor + b'"' in configure
        assert version in one["appdaemon/_docs/index.html"]
        assert b"_licenses/NOTICES.txt" in one["appdaemon/_docs/index.html"]
        notices = one["appdaemon/_docs/_licenses/NOTICES.txt"]
        for component in (b"Lato", b"Font Awesome", b"Roboto Slab", b"jQuery", b"clipboard.js", b"OpenShot"):
            assert component in notices
        assert b"SIL OPEN FONT LICENSE Version 1.1" in one["appdaemon/_docs/_licenses/OFL-1.1.txt"]
        assert b"Permission is hereby granted" in one["appdaemon/_docs/_licenses/MIT.txt"]
        assert b"Apache License" in one["appdaemon/_docs/_licenses/Apache-2.0.md"]
        assert b"GNU GENERAL PUBLIC LICENSE" in one["appdaemon/_docs/_licenses/docutils/licenses/licenses/gpl-3-0.txt"]
        for package in ("sphinx", "sphinx-rtd-theme", "sphinx-copybutton", "pygments", "snowballstemmer", "docutils"):
            assert any(name.startswith(f"appdaemon/_docs/_licenses/{package}/") and not name.endswith("/") for name in one)
        assert not any("/_sources/" in name or name.endswith((".buildinfo", "objects.inv")) for name in one if not name.endswith("/"))
        for name, data in one.items():
            if name.endswith(".html"):
                parser = Assets()
                parser.feed(data.decode("utf-8"))
                assert not parser.external, (name, parser.external)
            elif name.endswith(".css"):
                assert not re.search(rb"url\s*\(\s*['\"]?(?:https?:)?//", data, re.IGNORECASE), name
