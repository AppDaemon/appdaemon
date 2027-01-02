import json
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from appdaemon.adctl import cli
from appdaemon.configuration import ConfigurationError, ConfigurationManagement
from appdaemon.models.config.yaml import MainConfig
from appdaemon.stream_client import AuthenticationError, PermissionDeniedError, RemoteOperationError, StreamClient, UnsupportedOperationError
from typer.testing import CliRunner


@pytest.fixture
def connection(monkeypatch):
    calls = []

    class Client:
        async def config_manage(self, action, *, expected_revision=None, edits=None):
            calls.append((action, expected_revision, edits))
            if action == "inspect":
                return {"revision": "r1", "values": {"server.port": 1}, "active_values": {"server.port": 2}}
            if action == "validate":
                return {"valid": True, "errors": [], "changes": ["server.port"]}
            return {"saved": True} if action == "save" else {"converted": True} if action == "convert" else {"version": 1, "fields": []}

    @asynccontextmanager
    async def open_connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", open_connection)
    return calls


def test_configuration_commands_use_online_contract(connection):
    runner = CliRunner()
    request = json.dumps({"edits": [{"path": ["server", "port"], "action": "set", "value": 1234}]})
    for args, content in (
        (["config", "metadata"], None),
        (["config", "show"], None),
        (["config", "show", "--active"], None),
        (["config", "validate", "-", "--revision", "r1"], request),
        (["config", "save", "-", "--revision", "r1"], request),
        (["config", "convert", "--revision", "r1"], None),
    ):
        result = runner.invoke(cli.app, ["--json", *args], input=content)
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        if "--active" in args:
            assert data["values"] == {"server.port": 2}
        elif args[-1] == "show":
            assert data["values"] == {"server.port": 1}
    edits = json.loads(request)["edits"]
    assert connection == [
        ("metadata", None, None),
        ("inspect", None, None),
        ("inspect", None, None),
        ("validate", "r1", edits),
        ("save", "r1", edits),
        ("convert", "r1", None),
    ]


def test_configuration_requires_revision_and_rejects_offline(connection):
    runner = CliRunner()
    for args in (["config", "validate", "-"], ["config", "save", "-"], ["config", "convert"]):
        assert runner.invoke(cli.app, args, input="[]").exit_code != 0
    result = runner.invoke(cli.app, ["--offline", "config", "save", "-", "--revision", "r1"], input="[]")
    assert result.exit_code != 0
    assert connection == []


def test_configuration_reads_edits_file(connection, tmp_path):
    edits = [{"path": ["appdaemon", "time_zone"], "action": "set", "value": "UTC"}]
    path = tmp_path / "edits.json"
    path.write_text(json.dumps({"edits": edits}), encoding="utf-8")
    result = CliRunner().invoke(cli.app, ["config", "save", str(path), "--revision", "r1"])
    assert result.exit_code == 0, result.output
    assert connection == [("save", "r1", edits)]


@pytest.mark.parametrize("action", ["validate", "save"])
def test_adctl_cannot_bypass_core_storage_mutation_eligibility(tmp_path, monkeypatch, action):
    path = tmp_path / "appdaemon.yaml"
    original = "appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\nstorage:\n  url: sqlite+aiosqlite:///synthetic-review.db\n"
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    revision = manager.execute({"action": "inspect"})["revision"]

    class Client:
        async def config_manage(self, action, *, expected_revision=None, edits=None):
            try:
                return manager.execute({"action": action, "expected_revision": expected_revision, "edits": edits})
            except ConfigurationError as error:
                raise RemoteOperationError(error.code, str(error)) from error

    @asynccontextmanager
    async def open_connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", open_connection)
    for proposed in [
        {"path": ["storage", "url"], "action": "set", "value": "sqlite+aiosqlite:///replacement.db"},
        {"path": ["storage", "url"], "action": "clear"},
        {"path": ["storage", "url"], "action": "reference", "reference": "secret", "key": "SYNTHETIC_DB"},
    ]:
        result = CliRunner().invoke(cli.app, ["config", action, "-", "--revision", revision], input=json.dumps([proposed]))
        assert result.exit_code != 0
        assert isinstance(result.exception, RemoteOperationError) and result.exception.code == "invalid_argument"
        assert path.read_text() == original


def test_configuration_invalid_input_and_errors_do_not_echo_secret(monkeypatch, connection):
    runner = CliRunner()
    secret = "sensitive-private-value"
    result = runner.invoke(cli.app, ["config", "save", "-", "--revision", "r1"], input='{"password":"' + secret + '"}')
    assert result.exit_code != 0
    assert secret not in result.output
    assert connection == []

    class Client:
        async def config_manage(self, *args, **kwargs):
            return {"valid": False, "errors": [{"path": "example", "code": "invalid", "message": f"invalid {secret}"}], "changes": []}

    @asynccontextmanager
    async def open_connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", open_connection)
    payload = json.dumps([{"path": ["password"], "action": "set", "value": secret}])
    result = runner.invoke(cli.app, ["--json", "config", "validate", "-", "--revision", "r1"], input=payload)
    assert result.exit_code != 0
    assert secret not in result.output
    assert "[redacted]" in result.stdout


def test_configuration_remote_error_does_not_echo_edit_value(monkeypatch):
    secret = "sensitive-private-value"

    class Client:
        async def config_manage(self, *args, **kwargs):
            raise RemoteOperationError("conflict", f"rejected {secret}")

    @asynccontextmanager
    async def open_connection(*args):
        yield Client()

    monkeypatch.setattr(cli, "stream_connection", open_connection)
    payload = json.dumps([{"path": ["password"], "action": "set", "value": secret}])
    result = CliRunner().invoke(cli.app, ["config", "save", "-", "--revision", "r1"], input=payload)
    assert isinstance(result.exception, RemoteOperationError)
    assert result.exception.code == "conflict"
    assert secret not in str(result.exception)


def test_configuration_authentication_error_propagates(monkeypatch):
    @asynccontextmanager
    async def denied(*args):
        raise PermissionDeniedError("Not permitted")
        yield

    monkeypatch.setattr(cli, "stream_connection", denied)
    result = CliRunner().invoke(cli.app, ["config", "metadata"])
    assert isinstance(result.exception, PermissionDeniedError)


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_stream_configuration_negotiation_and_feature_gate(supported):
    seen = []

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            seen.append(data)
            response = {"response_type": data["request_type"], "response_id": data["request_id"], "response_success": True}
            response["data"] = {"version": "5.0.0", "features": ["config_management_v1"] if supported else []} if data["request_type"] == "hello" else {"saved": True}
            await socket.send_json(response)
        return socket

    app = web.Application()
    app.router.add_get("/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with StreamClient(f"http://127.0.0.1:{port}") as client:
            assert seen[0]["data"]["features"] == ["config_management_v1"]
            if supported:
                edits = [{"path": ["x"], "action": "clear"}]
                assert await client.config_manage("save", expected_revision="r1", edits=edits) == {"saved": True}
                assert seen[1]["data"] == {"action": "save", "expected_revision": "r1", "edits": edits}
            else:
                with pytest.raises(UnsupportedOperationError):
                    await client.config_manage("save", expected_revision="r1", edits=[])
                with pytest.raises(UnsupportedOperationError):
                    await client.request("config_manage", {"action": "inspect"})
                assert len(seen) == 1
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_token_still_requires_managed_authentication_confirmation():
    seen = []

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            seen.append(data)
            await socket.send_json({"response_type": "hello", "response_id": data["request_id"], "response_success": True, "data": {"version": "5.0.0"}})
        return socket

    app = web.Application()
    app.router.add_get("/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(AuthenticationError):
            await StreamClient(f"http://127.0.0.1:{port}", token="test-token").connect()
        assert seen[0]["data"] == {
            "client_name": "appdaemon-stream-client",
            "token": "test-token",
            "features": ["config_management_v1"],
        }
    finally:
        await runner.cleanup()
