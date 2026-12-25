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
        env=env,
    )
    stdout, stderr = await process.communicate()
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
