import io
import json
from pathlib import Path

from appdaemon.adctl import cli
from appdaemon.adctl.__main__ import normalize_trailing_help
from appdaemon.adctl.cli import app
from appdaemon.adctl.exceptions import InvalidArgumentError
from appdaemon.adctl.presentation import print_json, safe_text
from appdaemon.adctl.profiles import ProfileStore
from rich.console import Console
from typer.testing import CliRunner


def test_profile_store_round_trip(tmp_path: Path):
    store = ProfileStore(tmp_path)
    store.add("home", "http://localhost:5050")
    store.add("development", "https://ad.example.com/ad")

    data = store.load()
    assert data["default"] == "home"
    assert data["profiles"]["development"]["url"] == "https://ad.example.com/ad"

    store.use("development")
    url, selected = store.resolve(profile="development")
    assert url == "https://ad.example.com/ad"
    assert selected == "development"


def test_profile_cli_is_local(tmp_path: Path):
    runner = CliRunner()
    first = runner.invoke(app, ["--client-config-dir", str(tmp_path), "profile", "add", "home"])
    assert first.exit_code == 0

    listed = runner.invoke(app, ["--client-config-dir", str(tmp_path), "--json", "profile", "list"])
    assert listed.exit_code == 0
    assert '"default": "home"' in listed.stdout


def test_auth_status_accepts_json_after_subcommand(tmp_path: Path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["auth", "status", "--offline", "--config-dir", str(tmp_path), "--json"],
    )
    assert result.exit_code == 0, result.exception
    assert '"provisioned": false' in result.stdout


def test_auth_password_policy_accepts_json_after_subcommand(tmp_path: Path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["auth", "password-policy", "--offline", "--config-dir", str(tmp_path), "--json"],
    )
    assert result.exit_code == 0, result.exception
    assert '"enabled": true' in result.stdout


def test_global_options_are_normalized_after_state_subcommands():
    assert cli.normalize_global_options(
        ["state", "get", "sensor.temperature", "--json", "--url", "http://localhost:5050"]
    ) == [
        "--json",
        "--url",
        "http://localhost:5050",
        "state",
        "get",
        "sensor.temperature",
    ]

    runner = CliRunner()
    result = runner.invoke(
        app,
        ["state", "list", "--json", "--offline"],
    )
    assert isinstance(result.exception, InvalidArgumentError)


def test_profile_show_human_readable_output(tmp_path: Path):
    ProfileStore(tmp_path).add("home", "http://localhost:5050")
    result = CliRunner().invoke(
        app, ["--client-config-dir", str(tmp_path), "--no-color", "profile", "show", "home"]
    )
    assert result.exit_code == 0, result.exception
    assert "URL: http://localhost:5050" in result.stdout
    assert "Default: yes" in result.stdout


def test_resource_help_is_available_without_connection():
    runner = CliRunner()
    assert runner.invoke(app, ["state", "--help"]).exit_code == 0
    assert runner.invoke(app, ["state", "get", "--help"]).exit_code == 0
    assert runner.invoke(app, ["profile", "--help"]).exit_code == 0


def test_trailing_help_acts_as_help_option():
    runner = CliRunner()
    for args in (
        ["help"],
        ["state", "help"],
        ["state", "get", "help"],
        ["state", "get", "sensor.temperature", "help"],
    ):
        normalized = normalize_trailing_help(args)
        result = runner.invoke(app, normalized)
        assert normalized[-1] == "--help"
        assert result.exit_code == 0
        assert "Usage:" in result.stdout


def test_state_commands_default_to_default_namespace(monkeypatch, tmp_path):
    for name in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_PASSWORD", "ADCTL_COOKIE"):
        monkeypatch.delenv(name, raising=False)
    requests = []

    class FakeStreamClient:
        def __init__(self, *args, **kwargs):
            assert kwargs["client_name"] == "adctl"
            self.server_version = "5.0.0"
            self.stream_version = 1

        async def connect(self):
            return None

        async def close(self):
            return None

        async def request(self, request_type, data):
            requests.append((request_type, data))
            return {"sensor.temperature": {"state": "20"}}

    monkeypatch.setattr(cli, "StreamClient", FakeStreamClient)
    runner = CliRunner()
    listed = runner.invoke(
        app,
        [
            "state",
            "list",
            "--client-config-dir",
            str(tmp_path),
            "--url",
            "http://localhost:5050",
            "--json",
        ],
    )
    fetched = runner.invoke(
        app,
        [
            "state",
            "get",
            "sensor.temperature",
            "--client-config-dir",
            str(tmp_path),
            "--url",
            "http://localhost:5050",
            "--json",
        ],
    )

    assert listed.exit_code == 0
    assert fetched.exit_code == 0
    assert requests == [
        ("get_state", {"namespace": "default"}),
        ("get_state", {"namespace": "default", "entity_id": "sensor.temperature"}),
    ]


def test_safe_rich_rendering_does_not_interpret_markup_or_controls():
    output = io.StringIO()
    value = "[bold red]remote[/bold red]\x1b[2J\x07\r"
    Console(file=output, force_terminal=True, markup=False).print(safe_text(value))
    rendered = output.getvalue()
    assert "[bold red]remote[/bold red]" in rendered
    assert "\x1b[2J" not in rendered
    assert "\x07" not in rendered
    assert "\r" not in rendered


def test_json_output_escapes_controls_without_changing_decoded_values(monkeypatch, capsys):
    value = {"state": "remote\x1b[2J"}
    print_json(value)
    output = capsys.readouterr().out
    assert "\\u001b" in output
    assert json.loads(output) == value
