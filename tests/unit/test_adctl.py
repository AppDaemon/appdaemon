import asyncio
import getpass
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import warnings
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from appdaemon.adctl import auth_management, cli
from appdaemon.adctl.__main__ import normalize_trailing_help
from appdaemon.adctl.cli import app
from appdaemon.adctl.exceptions import InvalidArgumentError, OperationConflictError
from appdaemon.adctl.presentation import print_json, safe_text
from appdaemon.adctl.profiles import ProfileStore
from appdaemon.auth import AuthManager
from appdaemon.storage import DatabaseOwnershipError, Storage
from rich.console import Console
from typer.testing import CliRunner


@pytest.mark.ci
def test_secure_password_prompt_rejects_echoing_terminal(monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    def insecure_prompt(*args, **kwargs):
        warnings.warn("Cannot hide password", getpass.GetPassWarning)

    monkeypatch.setattr(cli.typer, "prompt", insecure_prompt)
    with pytest.raises(InvalidArgumentError, match="Unable to hide"):
        cli.secure_password_prompt("Password")


@pytest.mark.ci
@pytest.mark.parametrize(
    ("failure", "error_type"),
    [(OSError("network down"), cli.ConnectionError), (TimeoutError(), cli.StreamTimeoutError)],
)
def test_interactive_logout_failure_reports_possible_abandoned_session(monkeypatch, failure, error_type):
    class Response:
        status = 200

        def __init__(self):
            self.cookies = {"ad_session": type("Cookie", (), {"value": "test-session"})()}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return {"csrf_token": "csrf"}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def get(self, *args, **kwargs):
            return Response()

        def post(self, url, **kwargs):
            if url.endswith("/logout"):
                raise failure
            return Response()

    monkeypatch.setattr(cli.aiohttp, "ClientSession", lambda **kwargs: Session())
    monkeypatch.setattr(cli.typer, "prompt", lambda *args, **kwargs: "user")
    monkeypatch.setattr(cli, "secure_password_prompt", lambda *args, **kwargs: "password")

    async def exercise():
        with pytest.raises(error_type, match="temporary session may remain active"):
            async with cli.interactive_session("http://localhost:5050", 10):
                pass

    asyncio.run(exercise())


@pytest.mark.ci
@pytest.mark.parametrize(
    ("operation", "message"),
    [("self.token.create", "token creation may have completed"), ("self.session.revoke", "may or may not have completed")],
)
def test_ambiguous_management_failure_is_not_retried(monkeypatch, operation, message):
    calls = []

    class Client:
        async def request(self, request_type, data):
            calls.append((request_type, data["operation"]))
            raise cli.ConnectionError("disconnected")

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "run_online", lambda ctx: ("http://localhost:5050", None, None, {"quiet": False}))
    monkeypatch.setattr(cli, "stream_connection", connection)
    with pytest.raises(cli.ConnectionError, match=message):
        auth_management.run(None, operation)
    assert calls == [("auth_manage", operation)]


@pytest.mark.ci
def test_token_creation_server_error_warns_of_possible_commit_without_retry(monkeypatch, capsys):
    calls = []

    class Client:
        async def request(self, request_type, data):
            calls.append(data["operation"])
            raise cli.RemoteOperationError("unavailable", "storage unavailable")

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "run_online", lambda ctx: ("http://localhost:5050", None, None, {"quiet": False}))
    monkeypatch.setattr(cli, "stream_connection", connection)
    with pytest.raises(cli.RemoteOperationError) as error:
        auth_management.run(None, "self.token.create")
    assert error.value.code == "unavailable"
    assert calls == ["self.token.create"]
    assert "may have completed" in capsys.readouterr().err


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
    assert json.loads(result.stdout)["managed_external_authentication_active"] is None


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        (
            "appdaemon.yaml",
            ("appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\nhttp:\n  url: http://localhost:5050\n  password: !secret web_password\n  trusted_proxies: [127.0.0.1]\n"),
        ),
        (
            "appdaemon.toml",
            ('[appdaemon]\nlatitude = 0\nlongitude = 0\nelevation = 0\ntime_zone = "UTC"\n[http]\nurl = "http://localhost:5050"\npassword = "!secret web_password"\ntrusted_proxies = ["127.0.0.1"]\n'),
        ),
    ],
)
def test_auth_validate_preserves_config_and_requires_administrator(tmp_path: Path, filename, content):
    config = tmp_path / filename
    config.write_text(content, encoding="utf-8")
    config.chmod(0o640)
    (tmp_path / "secrets.yaml").write_text("web_password: test-secret\n", encoding="utf-8")
    (tmp_path / "secrets.toml").write_text('web_password = "test-secret"\n', encoding="utf-8")
    runner = CliRunner()
    common = ["--offline", "--config-dir", str(tmp_path)]
    missing = runner.invoke(app, ["auth", "validate", *common, "--json"])
    assert isinstance(missing.exception, InvalidArgumentError)
    assert "administrator" in str(missing.exception)
    password = "first long password"
    bootstrap = runner.invoke(app, ["auth", "bootstrap", *common], input=f"admin\n{password}\n{password}\n")
    assert bootstrap.exit_code == 0, bootstrap.exception
    valid = runner.invoke(app, ["auth", "validate", *common, "--json"])
    assert valid.exit_code == 0, valid.exception
    result = json.loads(valid.stdout)
    assert result["validated"] and not result["managed_external_authentication_active"]
    assert result["config_file"] == str(config)
    assert config.read_text(encoding="utf-8") == content
    assert config.stat().st_mode & 0o777 == 0o640


def test_auth_validate_rejects_bad_proxy_and_database_ownership(tmp_path: Path):
    config = tmp_path / "appdaemon.yaml"
    base = "appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\n"
    config.write_text(base + "http:\n  url: http://localhost:5050\n  trusted_proxies: [not-an-address]\n", encoding="utf-8")
    runner = CliRunner()
    args = ["auth", "validate", "--offline", "--config-dir", str(tmp_path)]
    result = runner.invoke(app, args)
    assert isinstance(result.exception, InvalidArgumentError)
    assert "proxy" in str(result.exception)
    config.write_text(base, encoding="utf-8")
    owner = Storage(tmp_path).database_ownership()
    owner.acquire()
    try:
        result = runner.invoke(app, args)
        assert isinstance(result.exception, OperationConflictError)
    finally:
        owner.release()


@pytest.mark.parametrize(("storage", "database"), [("", "appdaemon.db"), ("storage:\n  url: sqlite+aiosqlite:///custom.db\n", "custom.db")])
def test_auth_validate_custom_database_and_copied_stale_lock(tmp_path: Path, storage, database):
    source = tmp_path / "source"
    source.mkdir()
    content = "appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\n" + storage
    (source / "appdaemon.yaml").write_text(content, encoding="utf-8")
    runner = CliRunner()
    args = ["--offline", "--config-dir", str(source)]
    password = "first long password"
    result = runner.invoke(app, ["auth", "bootstrap", *args], input=f"admin\n{password}\n{password}\n")
    assert result.exit_code == 0, result.exception
    copied = tmp_path / "copied"
    shutil.copytree(source, copied)
    result = runner.invoke(app, ["auth", "validate", "--offline", "--config-dir", str(copied), "--json"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["database"] == str(copied / ".storage" / database)


@pytest.mark.parametrize(
    "extra",
    ["auth:\n  mode: invalid\n", "http:\n  url: http://localhost:5050\n  transport: sockjs\n", "http:\n  trusted_proxies: []\n"],
)
def test_auth_validate_rejects_invalid_auth_or_http(tmp_path: Path, extra):
    base = "appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\n"
    (tmp_path / "appdaemon.yaml").write_text(base + extra, encoding="utf-8")
    result = CliRunner().invoke(app, ["auth", "validate", "--offline", "--config-dir", str(tmp_path)])
    assert isinstance(result.exception, InvalidArgumentError)


def test_auth_validate_rejects_unresolved_toml_secret(tmp_path: Path):
    config = '[appdaemon]\nlatitude = 0\nlongitude = 0\nelevation = 0\ntime_zone = "UTC"\n[http]\nurl = "http://localhost:5050"\npassword = "!secret missing"\n'
    (tmp_path / "appdaemon.toml").write_text(config, encoding="utf-8")
    result = CliRunner().invoke(app, ["auth", "validate", "--offline", "--config-dir", str(tmp_path)])
    assert isinstance(result.exception, InvalidArgumentError)
    assert (tmp_path / "appdaemon.toml").read_text(encoding="utf-8") == config


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("appdaemon.yaml", "appdaemon: {}\nstorage:\n  url: sqlite+aiosqlite:///custom storage.db\n"),
        ("appdaemon.toml", '[appdaemon]\n[storage]\nurl = "sqlite+aiosqlite:///custom storage.db"\n'),
    ],
)
def test_offline_auth_uses_configured_database(tmp_path: Path, filename, content):
    database = tmp_path / "custom storage.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE auth_users (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO auth_users DEFAULT VALUES")
    (tmp_path / filename).write_text(content, encoding="utf-8")
    # Relative storage URLs are resolved under the configuration directory's .storage directory.
    configured_database = tmp_path / ".storage" / database.name
    configured_database.parent.mkdir()
    database.rename(configured_database)
    runner = CliRunner()
    common = ["--offline", "--config-dir", str(tmp_path)]
    status = runner.invoke(app, ["auth", "status", *common, "--json"])
    assert status.exit_code == 0, status.exception
    assert json.loads(status.stdout)["user_count"] == 1
    assert json.loads(status.stdout)["database"] == str(configured_database)
    configured_database.unlink()
    password = "first long password"
    bootstrap = runner.invoke(app, ["auth", "bootstrap", *common], input=f"admin\n{password}\n{password}\n")
    assert bootstrap.exit_code == 0, bootstrap.exception
    replacement = "replacement password"
    recovery = runner.invoke(app, ["auth", "reset-password", "admin", *common], input=f"{replacement}\n{replacement}\n")
    assert recovery.exit_code == 0, recovery.exception
    assert configured_database.is_file()
    assert not (tmp_path / ".storage" / "appdaemon.db").exists()


def test_offline_administration_respects_shared_database_process_lock(tmp_path: Path):
    database = tmp_path / "shared.db"
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "appdaemon.yaml").write_text(f"appdaemon: {{}}\nstorage:\n  url: sqlite+aiosqlite:///{database}\n", encoding="utf-8")
    code = "import sys; from appdaemon.storage import Storage; lock = Storage(sys.argv[1], sys.argv[2]).database_ownership(); lock.acquire(); print('ready', flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path), f"sqlite+aiosqlite:///{database}"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            assert process.stdout.readline().strip() == "ready"
            password = "first long password"
            args = ["auth", "bootstrap", "--offline", "--config-dir", str(config_dir)]
            result = CliRunner().invoke(app, args, input=f"admin\n{password}\n{password}\n")
            assert isinstance(result.exception, OperationConflictError)
            assert not database.exists()
        finally:
            process.terminate()
            process.wait(timeout=10)
    result = CliRunner().invoke(app, args, input=f"admin\n{password}\n{password}\n")
    assert result.exit_code == 0, result.exception
    assert database.is_file()


@pytest.mark.parametrize("configuration", ["not-a-mapping\n", "appdaemon: []\n", "appdaemon: {}\nauth: []\n"])
def test_offline_auth_rejects_invalid_configuration(tmp_path: Path, configuration):
    (tmp_path / "appdaemon.yaml").write_text(configuration, encoding="utf-8")
    result = CliRunner().invoke(app, ["auth", "bootstrap", "--offline", "--config-dir", str(tmp_path)])
    assert isinstance(result.exception, InvalidArgumentError)
    assert not (tmp_path / ".storage").exists()


def test_offline_bootstrap_and_recovery_use_same_database(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\n", encoding="utf-8")
    runner = CliRunner()
    common = ["--offline", "--config-dir", str(tmp_path)]
    original = "first long password"
    replacement = "replacement password"
    bootstrap = runner.invoke(app, ["auth", "bootstrap", *common], input=f"admin\n{original}\n{original}\n")
    assert bootstrap.exit_code == 0, bootstrap.exception
    status = runner.invoke(app, ["auth", "status", *common, "--json"])
    assert json.loads(status.stdout)["user_count"] == 1
    recovery = runner.invoke(app, ["auth", "reset-password", "admin", *common], input=f"{replacement}\n{replacement}\n")
    assert recovery.exit_code == 0, recovery.exception
    assert original not in bootstrap.stdout
    assert replacement not in recovery.stdout

    async def verify_login():
        storage = Storage(tmp_path)
        await storage.initialize()
        auth = AuthManager(storage, runtime_lifecycle=False)
        context, _ = await auth.login("admin", replacement)
        assert "auth.manage" in context.effective_capabilities
        await storage.dispose()

    asyncio.run(verify_login())


def test_offline_auth_uses_production_configuration_precedence(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\nstorage:\n  url: sqlite+aiosqlite:///yaml.db\n", encoding="utf-8")
    (tmp_path / "appdaemon.toml").write_text('[appdaemon]\n[storage]\nurl = "sqlite+aiosqlite:///toml.db"\n', encoding="utf-8")
    status = CliRunner().invoke(app, ["auth", "status", "--offline", "--config-dir", str(tmp_path), "--json"])
    assert status.exit_code == 0, status.exception
    assert json.loads(status.stdout)["database"] == str(tmp_path / ".storage" / "toml.db")


def test_offline_bootstrap_requires_configuration(tmp_path: Path):
    result = CliRunner().invoke(app, ["auth", "bootstrap", "--offline", "--config-dir", str(tmp_path)])
    assert isinstance(result.exception, InvalidArgumentError)
    assert not (tmp_path / ".storage").exists()


@pytest.mark.parametrize("filename", ["database?timeout=10", "database%20name"])
def test_offline_rejects_ambiguous_sqlite_urls(tmp_path: Path, filename: str):
    (tmp_path / "appdaemon.yaml").write_text(f"appdaemon: {{}}\nstorage:\n  url: sqlite+aiosqlite:///{filename}\n", encoding="utf-8")
    result = CliRunner().invoke(app, ["auth", "bootstrap", "--offline", "--config-dir", str(tmp_path)])
    assert isinstance(result.exception, InvalidArgumentError)
    assert not (tmp_path / ".storage").exists()


def test_database_ownership_rejects_hardlinked_database(tmp_path: Path):
    storage = Storage(tmp_path)
    assert storage.database_path is not None
    storage.database_path.parent.mkdir()
    storage.database_path.touch()
    (tmp_path / "alias.db").hardlink_to(storage.database_path)
    with pytest.raises(DatabaseOwnershipError, match="multiple hard links"):
        storage.database_ownership().acquire()


def test_auth_password_policy_accepts_json_after_subcommand(tmp_path: Path):
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["auth", "password-policy", "--offline", "--config-dir", str(tmp_path), "--json"],
    )
    assert result.exit_code == 0, result.exception
    assert '"enabled": true' in result.stdout


def test_global_options_are_normalized_after_state_subcommands():
    assert cli.normalize_global_options(["state", "get", "sensor.temperature", "--json", "--url", "http://localhost:5050"]) == [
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
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "--no-color", "profile", "show", "home"])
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
