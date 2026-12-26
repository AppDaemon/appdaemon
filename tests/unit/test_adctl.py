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
from appdaemon.adctl import __main__ as adctl_main
from appdaemon.adctl import auth_management, cli
from appdaemon.adctl.__main__ import normalize_trailing_help
from appdaemon.adctl.cli import app
from appdaemon.adctl.exceptions import InvalidArgumentError, OperationConflictError
from appdaemon.adctl.presentation import print_json, safe_text
from appdaemon.adctl.profiles import ProfileStore
from appdaemon.auth import AuthManager
from appdaemon.storage import DatabaseOwnershipError, Storage, StorageError
from rich.console import Console
from typer.testing import CliRunner


@pytest.mark.ci
def test_global_version_is_local():
    result = subprocess.run(
        [sys.executable, "-m", "appdaemon.adctl", "--url", "http://127.0.0.1:1", "--version"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == cli.__version__


@pytest.mark.ci
def test_bootstrap_retries_invalid_and_mismatched_passwords_with_json(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\n", encoding="utf-8")
    valid = "a valid long password"
    result = subprocess.run(
        [sys.executable, "-m", "appdaemon.adctl", "--json", "--offline", "--config-dir", str(tmp_path), "auth", "bootstrap"],
        input=f"admin\nshort\nshort\n{valid}\nwrong-confirmation\n{valid}\n{valid}\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["username"] == "admin"
    assert "at least 15 characters" in result.stderr
    assert "do not match" in result.stderr
    assert valid not in result.stdout + result.stderr
    assert "wrong-confirmation" not in result.stdout + result.stderr


@pytest.mark.ci
def test_bootstrap_password_prompt_cancellation(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "appdaemon.adctl", "--offline", "--config-dir", str(tmp_path), "auth", "bootstrap"],
        input="admin\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "Aborted" in result.stderr
    assert "Traceback" not in result.stderr
    assert not (tmp_path / ".storage" / "appdaemon.db").exists()


@pytest.mark.ci
def test_offline_force_override_still_allows_short_passwords(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\n", encoding="utf-8")
    args = [sys.executable, "-m", "appdaemon.adctl", "--offline", "--config-dir", str(tmp_path), "auth"]
    bootstrap = subprocess.run(args + ["bootstrap", "--force"], input="admin\nshort\nshort\n", text=True, capture_output=True, check=False)
    assert bootstrap.returncode == 0, bootstrap.stderr
    reset = subprocess.run(args + ["reset-password", "admin", "--force"], input="other\nother\n", text=True, capture_output=True, check=False)
    assert reset.returncode == 0, reset.stderr


@pytest.mark.ci
def test_offline_reset_resolves_user_before_password_prompt(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "appdaemon.adctl", "--offline", "--config-dir", str(tmp_path), "auth", "reset-password", "missing"],
        input="",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "User does not exist" in result.stderr
    assert "New password" not in result.stderr


@pytest.mark.ci
def test_offline_expected_error_has_no_traceback(tmp_path: Path):
    (tmp_path / "appdaemon.yaml").write_text("appdaemon: {}\n", encoding="utf-8")
    args = [sys.executable, "-m", "appdaemon.adctl", "--offline", "--config-dir", str(tmp_path), "auth", "bootstrap"]
    secret = "a valid long password"
    first = subprocess.run(args, input=f"admin\n{secret}\n{secret}\n", text=True, capture_output=True, check=False)
    assert first.returncode == 0, first.stderr
    second = subprocess.run(args, input=f"other\n{secret}\n{secret}\n", text=True, capture_output=True, check=False)
    assert second.returncode == 7
    assert "already been provisioned" in second.stderr
    assert "Traceback" not in second.stderr
    assert secret not in second.stdout + second.stderr


@pytest.mark.ci
@pytest.mark.parametrize("error_type", [StorageError, RuntimeError])
def test_error_reporting_does_not_expose_exception_secrets(monkeypatch, capsys, error_type):
    secret = "sensitive-password-and-token"

    def fail(**kwargs):
        raise error_type(secret)

    monkeypatch.setattr(adctl_main, "app", fail)
    assert adctl_main.main([]) == 1
    output = capsys.readouterr().err
    assert secret not in output
    if error_type is RuntimeError:
        assert error_type.__name__ in output
    else:
        assert "storage" in output


@pytest.mark.ci
def test_online_password_retry_and_error_redaction(monkeypatch, capsys):
    attempts = iter(["short", "a valid long password"])
    calls = []

    class Client:
        async def request(self, request_type, data):
            calls.append(data["operation"])
            if data["operation"] == "password_policy.get":
                return {"enabled": True, "min_length": 15, "max_length": 128, "reject_common_passwords": True}
            raise cli.RemoteOperationError("invalid_argument", f"rejected {data['password']}")

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "run_online", lambda ctx: ("http://localhost:5050", None, None, {"quiet": False}))
    monkeypatch.setattr(cli, "stream_connection", connection)
    monkeypatch.setattr(cli, "secure_password_prompt", lambda *args, **kwargs: next(attempts))
    with pytest.raises(cli.RemoteOperationError) as error:
        auth_management.run(None, "user.create", username="alice", force=False, prompt_new_password=True)
    assert error.value.code == "invalid_argument"
    assert "a valid long password" not in str(error.value)
    assert "[redacted]" in str(error.value)
    assert "at least 15 characters" in capsys.readouterr().err
    assert calls == ["password_policy.get", "user.create"]


@pytest.mark.ci
def test_stream_error_redacts_connection_credentials(monkeypatch):
    class Client:
        async def connect(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(cli, "StreamClient", lambda *args, **kwargs: Client())

    async def exercise():
        options = {"interactive": False, "timeout": 1, "token": "sensitive-token", "verbose": False}
        with pytest.raises(cli.RemoteOperationError) as error:
            async with cli.stream_connection("http://localhost:5050", None, None, options):
                raise cli.RemoteOperationError("invalid_argument", "failed with sensitive-token")
        assert error.value.code == "invalid_argument"
        assert "sensitive-token" not in str(error.value)
        assert "[redacted]" in str(error.value)

    asyncio.run(exercise())


@pytest.mark.ci
def test_online_invalid_policy_is_rejected_before_password_prompt(monkeypatch):
    class Client:
        async def request(self, request_type, data):
            return {"enabled": True}

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "run_online", lambda ctx: ("http://localhost:5050", None, None, {"quiet": False}))
    monkeypatch.setattr(cli, "stream_connection", connection)
    with pytest.raises(cli.ProtocolError, match="invalid password policy"):
        auth_management.run(None, "user.create", username="alice", prompt_new_password=True)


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


@pytest.mark.ci
def test_name_resolution_precedes_confirmation_and_preserves_uuid(monkeypatch):
    user_id = "11111111-1111-4111-8111-111111111111"
    group_id = "22222222-2222-4222-8222-222222222222"
    replacement_id = "33333333-3333-4333-8333-333333333333"
    calls = []
    replaced = False

    class Client:
        features = frozenset({"auth_management_uuid_v1"})

        async def request(self, request_type, data):
            calls.append(dict(data))
            if data["operation"] == "user.get":
                return {"id": replacement_id if replaced else user_id}
            if data["operation"] == "group.get":
                return {"id": group_id}
            raise cli.RemoteOperationError("not_found", "Original user was deleted")

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    def confirm(*args):
        nonlocal replaced
        replaced = True

    monkeypatch.setattr(cli, "run_online", lambda ctx: ("http://localhost:5050", None, None, {"quiet": False}))
    monkeypatch.setattr(cli, "stream_connection", connection)
    monkeypatch.setattr(auth_management, "confirm", confirm)
    with pytest.raises(cli.RemoteOperationError) as error:
        auth_management.run(None, "user.group.remove", username="alice", group="readers", confirmation="Confirm?")
    assert error.value.code == "not_found"
    assert calls == [
        {"operation": "user.get", "username": "alice"},
        {"operation": "group.get", "group": "readers"},
        {"operation": "user.group.remove", "user_id": user_id, "group_id": group_id},
    ]


@pytest.mark.ci
def test_rename_resolves_names_and_refuses_unadvertised_uuid_contract(monkeypatch):
    user_id = "11111111-1111-4111-8111-111111111111"
    calls = []

    class Client:
        features = frozenset({"auth_management_uuid_v1"})

        async def request(self, request_type, data):
            calls.append(dict(data))
            return {"id": user_id}

    client = Client()

    @asynccontextmanager
    async def connection(*args):
        yield client

    monkeypatch.setattr(cli, "run_online", lambda ctx: ("http://localhost:5050", None, None, {"quiet": True, "json": False}))
    monkeypatch.setattr(cli, "stream_connection", connection)
    auth_management.run(None, "user.rename", username="alice", new_username="alicia")
    assert calls == [
        {"operation": "user.get", "username": "alice"},
        {"operation": "user.rename", "user_id": user_id, "new_username": "alicia"},
    ]
    calls.clear()
    auth_management.run(None, "user.rename", user_id=user_id, new_username="alicia")
    assert calls == [{"operation": "user.rename", "user_id": user_id, "new_username": "alicia"}]
    client.features = frozenset()
    calls.clear()
    with pytest.raises(cli.ProtocolError, match="does not advertise"):
        auth_management.run(None, "user.rename", username="alice", new_username="alicia")
    assert not calls


@pytest.mark.ci
def test_rename_cli_explicit_uuid_selectors(monkeypatch):
    calls = []
    user_id = "11111111-1111-4111-8111-111111111111"
    group_id = "22222222-2222-4222-8222-222222222222"
    monkeypatch.setattr(auth_management, "run", lambda ctx, operation, **data: calls.append((operation, data)))
    runner = CliRunner()
    assert runner.invoke(app, ["auth", "user", "rename", user_id, "new-user", "--id"]).exit_code == 0
    assert runner.invoke(app, ["auth", "group", "rename", group_id, "new-group", "--id"]).exit_code == 0
    assert calls == [
        ("user.rename", {"user_id": user_id, "new_username": "new-user"}),
        ("group.rename", {"group_id": group_id, "new_name": "new-group"}),
    ]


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


def test_profile_token_cli_and_authentication_precedence(tmp_path, monkeypatch):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    for name in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_TOKEN", "ADCTL_PASSWORD", "ADCTL_COOKIE"):
        monkeypatch.delenv(name, raising=False)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    store.add("other", "http://other.example")
    runner = CliRunner()
    common = ["--client-config-dir", str(tmp_path)]
    default_token = "ad_at_" + "a" * 43
    other_token = "ad_at_" + "b" * 43
    monkeypatch.setenv("ADCTL_TOKEN", default_token)
    result = runner.invoke(app, common + ["profile", "token", "set", "--from-env", "--no-validate"])
    assert result.exit_code == 0, result.exception
    assert "private local file" in result.stderr
    assert default_token not in result.output
    monkeypatch.setenv("ADCTL_TOKEN", other_token)
    result = runner.invoke(app, common + ["--profile", "other", "profile", "token", "set", "--from-env", "--no-validate"])
    assert result.exit_code == 0, result.exception

    class Context:
        def __init__(self, profile=None, interactive=False):
            self.obj = {
                "offline": False, "client_config_dir": str(tmp_path), "verbose": False,
                "url": None, "profile": profile, "interactive": interactive,
            }

        def find_root(self):
            return self

    monkeypatch.delenv("ADCTL_TOKEN")
    url, password, cookie, options = cli.run_online(Context())
    assert (url, password, cookie, options["token"], options["stored_token"]) == (
        "http://default.example", None, None, default_token, True,
    )
    assert cli.run_online(Context("other"))[3]["token"] == other_token
    monkeypatch.setenv("ADCTL_TOKEN", "environment-secret")
    assert cli.run_online(Context())[3]["token"] == "environment-secret"
    interactive = cli.run_online(Context(interactive=True))
    assert interactive[3]["token"] is None and not interactive[3]["stored_token"]
    monkeypatch.delenv("ADCTL_TOKEN")
    result = runner.invoke(app, common + ["--json", "profile", "list"])
    assert result.exit_code == 0
    assert "secret" not in result.output
    result = runner.invoke(app, common + ["profile", "token", "remove"])
    assert result.exit_code == 0
    assert store.token("default") is None
    assert store.token("other") == other_token
    monkeypatch.setenv("ADCTL_PASSWORD", "legacy-password")
    _, password, _, options = cli.run_online(Context())
    assert password == "legacy-password" and options["token"] is None


def test_token_set_requires_explicit_noninteractive_input(tmp_path, monkeypatch):
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    monkeypatch.delenv("ADCTL_TOKEN", raising=False)
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set"])
    assert isinstance(result.exception, InvalidArgumentError)
    assert "requires a terminal" in str(result.exception)
    assert "Token:" not in result.output
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env"])
    assert isinstance(result.exception, InvalidArgumentError)
    assert "ADCTL_TOKEN must be set" in str(result.exception)


def test_offline_token_set_requires_explicit_unverified_override(tmp_path, monkeypatch):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    candidate = "ad_at_" + "a" * 43
    monkeypatch.setenv("ADCTL_TOKEN", candidate)
    args = ["--client-config-dir", str(tmp_path), "--offline", "--json", "profile", "token", "set", "--from-env"]
    result = CliRunner().invoke(app, args)
    assert isinstance(result.exception, InvalidArgumentError)
    assert "--no-validate" in str(result.exception)
    result = CliRunner().invoke(app, [*args, "--no-validate"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["verified"] is False
    assert "not verified" in result.stderr
    assert candidate not in result.output
    assert store.token("default") == candidate


def test_token_set_uses_hidden_terminal_prompt(tmp_path, monkeypatch, capsys):
    from appdaemon.adctl import profiles

    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    calls = []

    def prompt(label, **kwargs):
        calls.append((label, kwargs))
        return "ad_at_" + "a" * 43

    class Context:
        def __init__(self):
            self.obj = {
                "client_config_dir": str(tmp_path), "profile": None, "json": False,
                "quiet": False, "color": "never", "no_color": True, "offline": False,
            }

        def find_root(self):
            return self

    monkeypatch.setattr(cli.typer, "prompt", prompt)
    cli.profile_token_set(Context(), storage="auto", from_env=False, no_validate=True)
    assert calls == [("Token", {"hide_input": True, "confirmation_prompt": False, "err": True})]
    captured = capsys.readouterr()
    assert "ad_at_" + "a" * 43 not in captured.out + captured.err
    assert store.token("default") == "ad_at_" + "a" * 43


def test_token_set_validates_entered_credential_before_replacement(tmp_path, monkeypatch, capsys):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    store.add("other", "http://other.example")
    old = "ad_at_" + "a" * 43
    new = "ad_at_" + "b" * 43
    store.set_token("other", old, "file")
    monkeypatch.setenv("ADCTL_TOKEN", "ad_at_" + "c" * 43)
    monkeypatch.setenv("ADCTL_URL", "http://wrong.example")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "secure_password_prompt", lambda *args, **kwargs: new)
    calls = []

    class Client:
        async def get_auth_context(self):
            return {"username": "alice", "auth_method": "access_token", "capabilities": []}

    @asynccontextmanager
    async def connection(url, password, cookie, options):
        calls.append((url, password, cookie, options["token"], options["interactive"]))
        assert store.token("other") == old
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", connection)

    class Context:
        def find_root(self):
            return self

        obj = None

    context = Context()
    context.obj = {
        "client_config_dir": str(tmp_path), "profile": "other", "json": True, "quiet": False,
        "color": "never", "no_color": True, "timeout": 1, "interactive": True, "offline": False, "verbose": False,
    }
    cli.profile_token_set(context, storage="file", from_env=False, no_validate=False)
    assert calls == [("http://other.example", None, None, new, False)]
    assert store.token("other") == new
    result = json.loads(capsys.readouterr().out)
    assert result["verified"] is True
    assert result["identity"] == {"username": "alice", "auth_method": "access_token", "capabilities": []}


@pytest.mark.parametrize("token", ["", "abc", "ad_at_" + "x" * 42, "ad_at_" + "x" * 44, "ad_at_" + "x" * 42 + "!"])
@pytest.mark.parametrize("no_validate", [False, True])
def test_token_set_rejects_malformed_credentials_even_offline(tmp_path, monkeypatch, token, no_validate):
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    old = "ad_at_" + "a" * 43
    store.set_token("default", old, "file")
    monkeypatch.setenv("ADCTL_TOKEN", token)
    def unexpected_connection(*args, **kwargs):
        pytest.fail("Malformed credentials must not be sent")

    monkeypatch.setattr(cli, "StreamClient", unexpected_connection)
    args = ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env"]
    result = CliRunner().invoke(app, args + (["--no-validate"] if no_validate else []))
    assert isinstance(result.exception, InvalidArgumentError)
    assert "format" in str(result.exception).lower()
    if token:
        assert token not in str(result.exception)
    assert store.token("default") == old


@pytest.mark.parametrize("error_type", [cli.AuthenticationError, cli.ConnectionError, cli.StreamTimeoutError])
def test_token_set_connection_failure_preserves_previous_token(tmp_path, monkeypatch, error_type):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    old, candidate = "ad_at_" + "a" * 43, "ad_at_" + "b" * 43
    store.set_token("default", old, "file")
    monkeypatch.setenv("ADCTL_TOKEN", candidate)

    class Client:
        async def connect(self):
            raise error_type(f"failure {candidate}")

        async def close(self):
            pass

    monkeypatch.setattr(cli, "StreamClient", lambda *args, **kwargs: Client())
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env"])
    assert isinstance(result.exception, error_type)
    assert candidate not in str(result.exception) + result.output
    assert "Stored local token" not in result.output
    assert store.token("default") == old


def test_token_set_redacts_cleanup_failure_and_preserves_previous_token(tmp_path, monkeypatch):
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    old, candidate = "ad_at_" + "a" * 43, "ad_at_" + "b" * 43
    store.set_token("default", old, "file")
    monkeypatch.setenv("ADCTL_TOKEN", candidate)

    class Client:
        async def connect(self):
            pass

        async def get_auth_context(self):
            return {"username": "alice", "auth_method": "access_token", "capabilities": []}

        async def close(self):
            raise cli.ConnectionError(f"cleanup failed {candidate}")

    monkeypatch.setattr(cli, "StreamClient", lambda *args, **kwargs: Client())
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env"])
    assert isinstance(result.exception, cli.ConnectionError)
    assert candidate not in str(result.exception) + result.output
    assert store.token("default") == old


def test_token_set_rejects_identity_that_contains_credential(tmp_path, monkeypatch):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    candidate = "ad_at_" + "b" * 43
    monkeypatch.setenv("ADCTL_TOKEN", candidate)

    class Client:
        async def get_auth_context(self):
            return {"username": candidate, "auth_method": "access_token", "capabilities": []}

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", connection)
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env"])
    assert isinstance(result.exception, cli.ProtocolError)
    assert candidate not in str(result.exception) + result.output
    assert store.token("default") is None


def test_token_set_shows_verified_human_identity(tmp_path, monkeypatch):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    candidate = "ad_at_" + "b" * 43
    monkeypatch.setenv("ADCTL_TOKEN", candidate)

    class Client:
        async def get_auth_context(self):
            return {"username": "alice", "auth_method": "access_token", "capabilities": ["state.read"]}

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", connection)
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "--no-color", "profile", "token", "set", "--from-env"])
    assert result.exit_code == 0, result.exception
    assert "alice" in result.stdout
    assert "access_token" in result.stdout
    assert "state.read" in result.stdout
    assert candidate not in result.output
    assert store.token("default") == candidate


def test_token_set_storage_failure_is_not_reported_as_success(tmp_path, monkeypatch):
    from appdaemon.adctl import profiles
    from appdaemon.adctl.exceptions import PermissionDeniedError

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    old, candidate = "ad_at_" + "a" * 43, "ad_at_" + "b" * 43
    store.set_token("default", old, "file")
    monkeypatch.setenv("ADCTL_TOKEN", candidate)

    class Client:
        async def get_auth_context(self):
            return {"username": "alice", "auth_method": "access_token", "capabilities": ["state.read"]}

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    def fail(*args):
        raise PermissionDeniedError("Cannot write the client credential file")

    monkeypatch.setattr(cli, "stream_connection", connection)
    monkeypatch.setattr(ProfileStore, "_save_private_file", fail)
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env", "--json"])
    assert isinstance(result.exception, PermissionDeniedError)
    assert not result.stdout
    assert candidate not in str(result.exception) + result.output
    assert store.token("default") == old


def test_token_set_rejects_profile_url_change_during_validation(tmp_path, monkeypatch):
    from appdaemon.adctl import profiles

    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://original.example")
    monkeypatch.setenv("ADCTL_TOKEN", "ad_at_" + "b" * 43)

    class Client:
        async def get_auth_context(self):
            store.add("default", "http://different.example")
            return {"username": "alice", "auth_method": "access_token", "capabilities": []}

    @asynccontextmanager
    async def connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", connection)
    result = CliRunner().invoke(app, ["--client-config-dir", str(tmp_path), "profile", "token", "set", "--from-env"])
    assert isinstance(result.exception, InvalidArgumentError)
    assert "URL changed" in str(result.exception)
    assert store.token("default") is None


def test_rejected_stored_token_does_not_retry_or_leak(monkeypatch):
    attempts = []

    class Client:
        async def connect(self):
            attempts.append("connect")
            raise cli.AuthenticationError("rejected secret-token")

        async def close(self):
            attempts.append("close")

    monkeypatch.setattr(cli, "StreamClient", lambda *args, **kwargs: Client())

    async def exercise():
        options = {"interactive": False, "stored_token": True, "timeout": 1, "token": "secret-token", "verbose": False}
        with pytest.raises(cli.AuthenticationError, match="Stored profile token was rejected") as error:
            async with cli.stream_connection("http://localhost:5050", None, None, options):
                pytest.fail("Rejected token must not connect")
        assert "secret-token" not in str(error.value)

    asyncio.run(exercise())
    assert attempts == ["connect", "close"]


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
