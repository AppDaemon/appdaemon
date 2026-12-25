import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from appdaemon.stream.adstream import ADStream

pytestmark = [pytest.mark.functional, pytest.mark.asyncio]


async def run_adctl(
    server_url: str,
    config_dir: str,
    *arguments: str,
    password: str = "integration-secret",
    input_data: str | None = None,
):
    env = os.environ.copy()
    for name in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_PASSWORD", "ADCTL_COOKIE", "ADCTL_TOKEN"):
        env.pop(name, None)
    env["ADCTL_PASSWORD"] = password
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "appdaemon.adctl",
        "--url",
        server_url,
        "--client-config-dir",
        config_dir,
        *arguments,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.PIPE if input_data is not None else None,
        env=env,
    )
    stdout, stderr = await process.communicate(input_data.encode() if input_data is not None else None)
    return process.returncode, stdout.decode(), stderr.decode()


async def test_cli_state_operations_against_appdaemon_stream(ad_obj, tmp_path):
    ad_obj.http = type(
        "TestHTTP",
        (),
        {
            "password": "integration-secret",
            "dashboard_obj": None,
            "stream_update": AsyncMock(),
        },
    )()
    ad_obj.auth.configure_legacy("integration-secret", 12)
    ad_obj.state.state["default"]["sensor.temperature"] = {
        "state": "21",
        "attributes": {"unit_of_measurement": "C"},
    }

    application = web.Application()
    ADStream(ad_obj, application, "ws")
    async with TestServer(application) as server:
        server_url = str(server.make_url("/"))
        for command in ("status", "version"):
            exit_code, stdout, stderr = await run_adctl(server_url, str(tmp_path), "--no-color", command)
            assert exit_code == 0, stderr
            assert "Server: " in stdout
            assert "Stream protocol: " in stdout
            assert "Traceback" not in stderr

        exit_code, stdout, stderr = await run_adctl(
            server_url,
            str(tmp_path),
            "--verbose",
            "--json",
            "state",
            "get",
            "sensor.temperature",
        )
        assert exit_code == 0, stderr
        assert json.loads(stdout) == {
            "state": "21",
            "attributes": {"unit_of_measurement": "C"},
        }
        assert "Connecting to AppDaemon" in stderr
        assert "integration-secret" not in stdout + stderr

        exit_code, stdout, stderr = await run_adctl(
            server_url,
            str(tmp_path),
            "--json",
            "state",
            "list",
        )
        assert exit_code == 0, stderr
        assert json.loads(stdout)["sensor.temperature"]["state"] == "21"

        exit_code, stdout, stderr = await run_adctl(
            server_url,
            str(tmp_path),
            "--json",
            "state",
            "get",
            "sensor.missing",
        )
        assert exit_code == 6
        assert stdout == ""
        assert "does not exist" in stderr

        exit_code, stdout, stderr = await run_adctl(
            server_url,
            str(tmp_path),
            "--json",
            "state",
            "list",
            password="wrong-password",
        )
        assert exit_code == 4
        assert "wrong-password" not in stdout + stderr


@pytest.mark.ci
@pytest.mark.parametrize(
    ("version", "identity_supported", "expected"),
    [
        ("4.6.1", False, "does not support identity discovery"),
        ("5.0.0", True, "legacy authentication mode"),
    ],
)
async def test_interactive_management_detects_unavailable_login_before_prompt(tmp_path, version, identity_supported, expected):
    async def stream(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = message.json()
            response = {"response_type": data["request_type"], "response_id": data["request_id"]}
            if data["request_type"] == "hello":
                response.update(response_success=True, data={"version": version})
            elif identity_supported:
                response.update(response_success=True, data={"principal": "legacy.anonymous", "auth_method": "legacy"})
            else:
                response.update(response_success=False, response_error="unavailable request", request=data)
            await ws.send_json(response)
        return ws

    application = web.Application()
    application.router.add_get("/stream", stream)
    async with TestServer(application) as server:
        code, stdout, stderr = await run_adctl(str(server.make_url("/")), str(tmp_path), "--interactive", "auth", "user", "list")
    assert code != 0
    assert stdout == ""
    assert expected in stderr
    assert "Username" not in stderr


@pytest.mark.ci
async def test_interactive_preflight_cannot_infer_mode_when_legacy_hello_requires_password(tmp_path):
    async def stream(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        data = await ws.receive_json()
        await ws.send_json(
            {
                "response_type": "hello",
                "response_id": data["request_id"],
                "response_success": False,
                "response_error": "authorization failed",
                "request": data,
            }
        )
        await ws.close()
        return ws

    application = web.Application()
    application.router.add_get("/stream", stream)
    async with TestServer(application) as server:
        code, stdout, stderr = await run_adctl(str(server.make_url("/")), str(tmp_path), "--interactive", "auth", "user", "list")
    assert code != 0 and not stdout
    assert "may be older" in stderr and "legacy authentication" in stderr
    assert "Username" not in stderr


@pytest.mark.ci
async def test_interactive_preflight_rejects_non_json_without_claiming_connection_failure(tmp_path):
    async def csrf(request):
        return web.Response(text="<html>proxy error</html>", content_type="text/html")

    application = web.Application()
    application.router.add_get("/api/appdaemon/auth/csrf", csrf)
    async with TestServer(application) as server:
        code, stdout, stderr = await run_adctl(str(server.make_url("/")), str(tmp_path), "--interactive", "auth", "user", "list")
    assert code == 1 and not stdout
    assert "Invalid managed login response" in stderr
    assert "Username" not in stderr


@pytest.mark.ci
@pytest.mark.parametrize(("status", "code", "message"), [(401, 4, "authentication"), (403, 5, "forbidden"), (429, 8, "rate limited"), (503, 1, "HTTP 503")])
async def test_interactive_preflight_distinguishes_http_failures(tmp_path, status, code, message):
    async def csrf(request):
        return web.Response(status=status)

    application = web.Application()
    application.router.add_get("/api/appdaemon/auth/csrf", csrf)
    async with TestServer(application) as server:
        result, stdout, stderr = await run_adctl(str(server.make_url("/")), str(tmp_path), "--interactive", "auth", "user", "list")
    assert result == code and not stdout
    assert message in stderr and "Username" not in stderr


@pytest.mark.ci
@pytest.mark.parametrize(("status", "code", "message"), [(401, 4, "invalid credentials"), (403, 5, "forbidden"), (429, 8, "rate limited"), (503, 1, "HTTP 503")])
async def test_interactive_login_distinguishes_server_failures(tmp_path, status, code, message):
    async def csrf(request):
        return web.json_response({"csrf_token": "test"})

    async def login(request):
        return web.Response(status=status)

    application = web.Application()
    application.router.add_get("/api/appdaemon/auth/csrf", csrf)
    application.router.add_post("/api/appdaemon/auth/login", login)
    async with TestServer(application) as server:
        result, stdout, stderr = await run_adctl(str(server.make_url("/")), str(tmp_path), "--interactive", "auth", "user", "list", input_data="alice\nwrong-password\n")
    assert result == code and not stdout.strip()
    assert message in stderr
    assert "wrong-password" not in stdout + stderr
