"""Run with the Python from an installed AppDaemon wheel, outside the checkout."""

import asyncio
import json
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import aiohttp
import appdaemon
import yaml

BIN = Path(sys.executable).parent
ADMIN_PASSWORD = "isolated first password"
USER_PASSWORD = "isolated reader password"
NEW_PASSWORD = "isolated replacement password"


def command(*args, input=None):
    result = subprocess.run(args, input=input, text=True, capture_output=True, timeout=30, cwd="/tmp", check=False)
    if result.returncode:
        raise AssertionError(f"command failed ({result.returncode}): {result.stdout} {result.stderr}")
    return result


async def start(directory, port):
    log = (directory / "server.log").open("a+")
    process = await asyncio.to_thread(subprocess.Popen, [str(BIN / "appdaemon"), "-c", str(directory)], cwd="/tmp", stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    async with aiohttp.ClientSession() as client:
        for _ in range(250):
            if process.poll() is not None:
                log.flush()
                raise AssertionError((directory / "server.log").read_text())
            try:
                async with client.get(base + "/readyz", timeout=1) as response:
                    if response.status == 200:
                        return process, log, base
            except (aiohttp.ClientError, TimeoutError):
                pass
            await asyncio.sleep(0.1)
    process.terminate()
    process.wait(timeout=20)
    log.close()
    raise AssertionError("Server did not become ready")


def stop(process, log):
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=20)
    log.close()
    assert process.returncode == 0


async def interactive(client, base, user, password):
    csrf = await (await client.get(base + "/api/appdaemon/auth/csrf")).json()
    response = await client.post(
        base + "/api/appdaemon/auth/login",
        headers={"Origin": base, "X-CSRF-Token": csrf["csrf_token"]},
        json={"username": user, "password": password},
    )
    assert response.status == 200, await response.text()
    ws = await client.ws_connect(base + "/stream", headers={"Origin": base})
    await ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "acceptance"}})
    assert (await ws.receive_json(timeout=5))["response_success"]
    return ws


async def request(ws, operation, **data):
    await ws.send_json({"request_type": "auth_manage", "request_id": "request", "data": {"operation": operation, **data}})
    response = await ws.receive_json(timeout=10)
    assert response["response_success"], response
    return response["data"]


async def exercise():
    assert "site-packages" in appdaemon.__file__, appdaemon.__file__
    with tempfile.TemporaryDirectory(prefix="appdaemon-installed-auth-") as temp:
        directory = Path(temp)
        (directory / "apps").mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = {
            "appdaemon": {"latitude": 0, "longitude": 0, "elevation": 0, "time_zone": "UTC"},
            "http": {"url": f"http://127.0.0.1:{port}"},
            "api": {},
            "auth": {"mode": "managed"},
        }
        (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        command(str(BIN / "adctl"), "--offline", "--config-dir", str(directory), "auth", "bootstrap", input=f"admin\n{ADMIN_PASSWORD}\n{ADMIN_PASSWORD}\n")
        process, log, base = await start(directory, port)
        try:
            async with (
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as admin_http,
                aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as user_http,
                aiohttp.ClientSession() as token_http,
            ):
                admin = await interactive(admin_http, base, "admin", ADMIN_PASSWORD)
                group_id = (await request(admin, "group.create", group="readers", description="Readers"))["id"]
                await request(admin, "group.capability.add", group_id=group_id, capability="state.read")
                user_id = (await request(admin, "user.create", username="reader", display_name="Reader", password=USER_PASSWORD))["id"]
                await request(admin, "user.group.add", user_id=user_id, group_id=group_id)
                created = await request(admin, "token.create", user_id=user_id, name="scoped", capabilities=["state.read"])
                token_id, credential = created["token"]["id"], created["credential"]
                headers = {"Authorization": f"Bearer {credential}"}
                assert (await token_http.get(base + "/api/appdaemon/state", headers=headers)).status == 200
                assert (await token_http.get(base + "/api/appdaemon/service/", headers=headers)).status == 403
                token_ws = await token_http.ws_connect(base + "/stream")
                await token_ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "token", "token": credential}})
                assert (await token_ws.receive_json(timeout=5))["response_success"]
                assert (await request(admin, "group.rename", group_id=group_id, new_name="viewers"))["id"] == group_id
                await request(admin, "group.capability.remove", group_id=group_id, capability="state.read")
                assert (await token_ws.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                await request(admin, "token.revoke", token_id=token_id)
                await request(admin, "group.capability.add", group_id=group_id, capability="state.read")
                user = await interactive(user_http, base, "reader", USER_PASSWORD)
                account = await request(user, "account.get")
                assert account["username"] == "reader"
                personal = await request(user, "self.token.create", name="personal", capabilities=["state.read"])
                personal_id = personal["token"]["id"]
                assert (await request(user, "self.token.get", token_id=personal_id))["name"] == "personal"
                assert (await request(user, "self.session.list"))[0]["current"]
                assert (await request(admin, "user.rename", user_id=user_id, new_username="reader-new"))["id"] == user_id
                assert (await user.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                assert (await token_http.get(base + "/api/appdaemon/state", headers={"Authorization": f"Bearer {personal['credential']}"})).status == 200
                user = await user_http.ws_connect(base + "/stream", headers={"Origin": base})
                await user.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "acceptance"}})
                identity = (await user.receive_json(timeout=5))["data"]["auth"]
                assert identity["user_id"] == user_id and identity["username"] == "reader-new"
                await user.send_json({"request_type": "auth_manage", "request_id": "deny", "data": {"operation": "user.list"}})
                assert (await user.receive_json(timeout=5))["error_code"] == "forbidden"
                sessions = await request(admin, "session.list", username="reader-new")
                assert any(item["valid"] for item in sessions)
                await request(admin, "session.revoke", session_id=account["current_session_id"])
                assert (await user.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                user = await interactive(user_http, base, "reader-new", USER_PASSWORD)
                await user.send_json(
                    {
                        "request_type": "auth_manage",
                        "request_id": "change",
                        "data": {"operation": "self.password.change", "current_password": USER_PASSWORD, "new_password": NEW_PASSWORD},
                    }
                )
                assert (await user.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                await request(admin, "password.reset", user_id=user_id, new_password=USER_PASSWORD)
                result = await asyncio.to_thread(
                    command,
                    str(BIN / "adctl"),
                    "--url",
                    base,
                    "--interactive",
                    "--json",
                    "auth",
                    "account",
                    "show",
                    input=f"reader-new\n{USER_PASSWORD}\n",
                )
                assert json.loads(result.stdout)["username"] == "reader-new"
                await admin.close()
        finally:
            stop(process, log)
        process, log, base = await start(directory, port)
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                user = await interactive(client, base, "reader-new", USER_PASSWORD)
                tokens = await request(user, "self.token.list")
                assert any(item["id"] == personal_id and item["valid"] for item in tokens)
                assert any(item["id"] == token_id and not item["valid"] for item in tokens)
                await user.close()
        finally:
            stop(process, log)
    print("PASS installed administrator, personal management, CLI, invalidation and restart")


if __name__ == "__main__":
    asyncio.run(exercise())
