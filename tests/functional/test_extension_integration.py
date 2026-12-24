import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
UV = shutil.which("uv")


def _write_config(config_dir: Path, port: int, enabled: bool) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "apps").mkdir(exist_ok=True)
    config = {
        "appdaemon": {
            "latitude": 40.7128,
            "longitude": -74.0060,
            "elevation": 0,
            "time_zone": "America/New_York",
            "total_threads": 0,
            "loglevel": "INFO",
        },
        "http": {"url": f"http://127.0.0.1:{port}"},
        "api": {},
        "extensions": {"example": {"enabled": enabled}},
    }
    (config_dir / "appdaemon.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False),
        encoding="utf-8",
    )


def _wait_for_status(url: str, timeout: float = 20) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except (urllib.error.URLError, TimeoutError):
            time.sleep(0.25)
    return 0


@pytest.mark.functional
@pytest.mark.skipif(UV is None, reason="uv is required to build and isolate the reference wheel")
def test_reference_extension_real_appdaemon_enabled_disabled_and_removed(tmp_path):
    dist_dir = tmp_path / "dist"
    subprocess.run(
        [UV, "build", "--wheel", "--out-dir", str(dist_dir)],
        cwd=ROOT / "examples" / "extension",
        check=True,
        capture_output=True,
        text=True,
    )
    wheel = next(dist_dir.glob("*.whl"))
    port = 5097

    def start_appdaemon(enabled: bool, with_wheel: bool):
        if with_wheel:
            config_name = "enabled-config" if enabled else "disabled-config"
        else:
            config_name = "removed-config"
        config_dir = tmp_path / config_name
        _write_config(config_dir, port, enabled)
        command = [UV, "run"]
        if with_wheel:
            command.extend(["--with", str(wheel)])
        command.extend(["appdaemon", "-c", str(config_dir)])
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=os.environ.copy(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return process

    process = start_appdaemon(True, True)
    try:
        assert _wait_for_status(f"http://127.0.0.1:{port}/example/") == 200
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/example/api/status", timeout=5) as response:
            assert response.status == 200
            assert b'"extension": "example"' in response.read()
    finally:
        process.terminate()
        process.wait(timeout=10)

    process = start_appdaemon(False, True)
    try:
        assert _wait_for_status(f"http://127.0.0.1:{port}/example/", timeout=5) in (404, 0)
        if _wait_for_status(f"http://127.0.0.1:{port}/example/", timeout=5) != 0:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/example/", timeout=5)
            except urllib.error.HTTPError as exc:
                assert exc.code == 404
    finally:
        process.terminate()
        process.wait(timeout=10)

    process = start_appdaemon(True, False)
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/example/", timeout=1)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    break
            except urllib.error.URLError:
                pass
            time.sleep(0.25)
        else:
            pytest.fail("AppDaemon did not become ready after package removal")
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.functional
@pytest.mark.skipif(UV is None, reason="uv is required for PEP 660 editable installation")
def test_reference_extension_editable_discovery(tmp_path):
    venv = tmp_path / "editable-env"
    subprocess.run([UV, "venv", str(venv)], check=True, capture_output=True, text=True)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        [UV, "pip", "install", "--python", str(python), "-e", str(ROOT / "examples" / "extension")],
        check=True,
        capture_output=True,
        text=True,
    )
    script = """
import importlib.metadata as md
eps = list(md.entry_points(group="appdaemon.extensions"))
ep = next(ep for ep in eps if ep.name == "example")
print(ep.value)
print(ep.dist.read_text("direct_url.json"))
"""
    result = subprocess.run(
        [str(python), "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "appdaemon_extension_example:extension" in result.stdout
    assert '"dir_info":{"editable":true}' in result.stdout.replace(" ", "")
