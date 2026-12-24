import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from appdaemon.adctl import __main__ as adctl_main
from appdaemon.stream_client import (
    AuthenticationError,
    ConnectionError,
    InvalidArgumentError,
    ProtocolError,
    TimeoutError,
)

pytestmark = pytest.mark.unit


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("error_type", "exit_code"),
    [(InvalidArgumentError, 2), (ConnectionError, 3), (AuthenticationError, 4), (ProtocolError, 1), (TimeoutError, 8)],
)
def test_stream_errors_are_mapped_by_cli(monkeypatch, capsys, error_type, exit_code):
    def fail(**kwargs):
        raise error_type("stream failure")

    monkeypatch.setattr(adctl_main, "app", fail)
    assert adctl_main.main([]) == exit_code
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stream failure" in captured.err


def run_adctl(tmp_path: Path, *arguments: str, env: dict[str, str] | None = None):
    child_env = os.environ.copy()
    for key in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_PASSWORD", "ADCTL_COOKIE"):
        child_env.pop(key, None)
    child_env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    if env:
        child_env.update(env)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "appdaemon.adctl",
            "--client-config-dir",
            str(tmp_path / "client"),
            *arguments,
        ],
        cwd=ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_process_exit_codes_for_invalid_options_and_missing_profiles(tmp_path: Path):
    invalid_combo = run_adctl(tmp_path, "--offline", "--url", "http://localhost", "version")
    assert invalid_combo.returncode == 2
    assert "Traceback" not in invalid_combo.stderr

    invalid_verbosity = run_adctl(tmp_path, "--offline", "--verbose", "--quiet", "version")
    assert invalid_verbosity.returncode == 2

    missing_profile = run_adctl(tmp_path, "profile", "show", "missing")
    assert missing_profile.returncode == 6
    assert "Traceback" not in missing_profile.stderr


def test_malformed_profile_file_is_a_clean_invalid_argument(tmp_path: Path):
    client_dir = tmp_path / "client"
    client_dir.mkdir()
    (client_dir / "adctl.toml").write_text(
        'default = "home"\nprofiles = "not-a-table"\n',
        encoding="utf-8",
    )
    result = run_adctl(tmp_path, "status")
    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    assert "profile collection" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        ("state", "list", "--namespace", ""),
        ("state", "get", "--namespace", "", "sensor.temperature"),
    ],
)
def test_empty_namespace_is_rejected_instead_of_defaulted(tmp_path: Path, command):
    result = run_adctl(tmp_path, "--url", "http://localhost:5050", *command)
    assert result.returncode == 2
    assert "Namespace cannot be empty" in result.stderr


def test_query_credentials_are_rejected_without_echoing_them(tmp_path: Path):
    secret_url = "https://appdaemon.example/?token=do-not-print"
    result = run_adctl(
        tmp_path,
        "profile",
        "add",
        "home",
        "--url",
        secret_url,
    )
    assert result.returncode == 2
    assert "do-not-print" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/proxy;token=SYNTHETIC_SECRET",
        "https://example.com/proxy%253Btoken=SYNTHETIC_SECRET/path",
    ],
)
def test_path_parameters_are_not_stored_or_printed(tmp_path: Path, url: str):
    added = run_adctl(tmp_path, "profile", "add", "home", "--url", url)
    direct = run_adctl(tmp_path, "--url", url, "status")
    environment = run_adctl(tmp_path, "status", env={"ADCTL_URL": url})
    for result in (added, direct, environment):
        assert result.returncode == 2
        assert "SYNTHETIC_SECRET" not in result.stdout + result.stderr
    assert not (tmp_path / "client" / "adctl.toml").exists()


def test_quiet_preserves_json_results_and_errors(tmp_path: Path):
    quiet_human = run_adctl(tmp_path, "--quiet", "profile", "add", "home")
    assert quiet_human.returncode == 0
    assert quiet_human.stdout == ""

    quiet_json = run_adctl(tmp_path, "--quiet", "--json", "profile", "add", "other")
    assert quiet_json.returncode == 0
    assert json.loads(quiet_json.stdout) == {
        "profile": "other",
        "url": "http://localhost:5050",
    }

    quiet_error = run_adctl(tmp_path, "--quiet", "profile", "show", "missing")
    assert quiet_error.returncode == 6
    assert "does not exist" in quiet_error.stderr


def test_json_diagnostics_stay_on_stderr_and_timeout_is_validated(tmp_path: Path):
    version = run_adctl(tmp_path, "--offline", "--verbose", "--json", "version")
    assert version.returncode == 0
    assert json.loads(version.stdout)["mode"] == "offline"
    assert "Showing local client version" in version.stderr

    invalid_timeout = run_adctl(tmp_path, "--timeout", "0", "--offline", "version")
    assert invalid_timeout.returncode == 2


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish", "powershell"])
def test_shell_completion_is_available(shell: str, tmp_path: Path):
    result = run_adctl(
        tmp_path,
        "--show-completion",
        shell,
        env={"_TYPER_COMPLETE_TEST_DISABLE_SHELL_DETECTION": "1"},
    )
    assert result.returncode == 0
    assert result.stdout


def test_color_modes_and_no_color_environment(tmp_path: Path):
    colored = run_adctl(tmp_path, "--color", "always", "profile", "add", "colored")
    assert colored.returncode == 0
    assert "\x1b[" in colored.stdout

    plain = run_adctl(tmp_path, "--no-color", "profile", "add", "plain")
    assert plain.returncode == 0
    assert "\x1b[" not in plain.stdout

    no_color_env = run_adctl(
        tmp_path,
        "--color",
        "always",
        "profile",
        "add",
        "environment",
        env={"NO_COLOR": ""},
    )
    assert no_color_env.returncode == 0
    assert "\x1b[" not in no_color_env.stdout
