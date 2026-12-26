import asyncio
import hashlib
import json
import logging
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest

from tests.functional.test_production_managed_auth import production_main, provision, server_base


@pytest.mark.ci
@pytest.mark.functional
def test_credentials_ownership_and_invalidation(tmp_path, logging_obj, caplog):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                loop.run_until_complete(ad.auth.create_user("alice", "Alice", password="alice long password"))
                loop.run_until_complete(ad.auth.create_user("bob", "Bob", password="bob longer password"))
                loop.run_until_complete(ad.auth.add_user_to_group(loop.run_until_complete(ad.auth.get_user("alice"))["id"], loop.run_until_complete(ad.auth.get_group("readers"))["id"]))
                loop.run_until_complete(ad.auth.add_user_to_group(loop.run_until_complete(ad.auth.get_user("bob"))["id"], loop.run_until_complete(ad.auth.get_group("readers"))["id"]))
                loop.run_until_complete(ad.auth.create_group("auth-managers", "Scoped auth capability"))
                loop.run_until_complete(ad.auth.assign_group_capability(loop.run_until_complete(ad.auth.get_group("auth-managers"))["id"], "auth.manage"))
                loop.run_until_complete(ad.auth.add_user_to_group(loop.run_until_complete(ad.auth.get_user("admin"))["id"], loop.run_until_complete(ad.auth.get_group("auth-managers"))["id"]))
                _, admin_token = loop.run_until_complete(ad.auth.create_access_token(loop.run_until_complete(ad.auth.get_user("admin"))["id"], "admin-scoped", capabilities={"auth.manage"}))
                ad.start()

                async def exercise():
                    base = await server_base(ad)
                    async with (
                        aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as admin_http,
                        aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as alice_http,
                        aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as bob_http,
                    ):

                        async def login(client, username, password):
                            csrf = await (await client.get(base + "/api/appdaemon/auth/csrf")).json()
                            response = await client.post(
                                base + "/api/appdaemon/auth/login",
                                headers={"Origin": base, "X-CSRF-Token": csrf["csrf_token"]},
                                json={"username": username, "password": password},
                            )
                            assert response.status == 200
                            ws = await client.ws_connect(base + "/stream", headers={"Origin": base})
                            await ws.send_json({"request_type": "hello", "request_id": "h", "data": {"client_name": username}})
                            assert (await ws.receive_json(timeout=5))["response_success"]
                            return ws

                        admin = await login(admin_http, "admin", "first long password")
                        alice = await login(alice_http, "alice", "alice long password")
                        bob = await login(bob_http, "bob", "bob longer password")

                        async def request(ws, operation, **data):
                            await ws.send_json({"request_type": "auth_manage", "request_id": "r", "data": {"operation": operation, **data}})
                            return await ws.receive_json(timeout=10)

                        account = (await request(alice, "account.get"))["data"]
                        bob_id = (await request(admin, "user.get", username="bob"))["data"]["id"]
                        assert account["username"] == "alice"
                        current_id = account["current_session_id"]
                        sessions = (await request(alice, "self.session.list"))["data"]
                        assert len(sessions) == 1 and sessions[0]["current"] and sessions[0]["id"] == current_id
                        assert (await request(alice, "user.list"))["error_code"] == "forbidden"
                        assert (await request(alice, "self.unknown"))["error_code"] == "forbidden"
                        assert (await request(alice, "self.token.list", username="bob"))["error_code"] == "invalid_argument"
                        assert (await request(alice, "self.token.create", username="bob", name="bad", capabilities=[]))["error_code"] == "invalid_argument"
                        assert (await request(bob, "self.session.get", session_id=current_id))["error_code"] == "not_found"
                        assert (await request(bob, "self.session.revoke", session_id=current_id))["error_code"] == "forbidden"
                        assert (await request(bob, "password.reset", username="alice", new_password="replacement password"))["error_code"] == "forbidden"
                        async with admin_http.ws_connect(base + "/stream") as scoped_admin:
                            await scoped_admin.send_json({"request_type": "hello", "request_id": "h", "data": {"client_name": "admin-token", "token": admin_token}})
                            assert (await scoped_admin.receive_json(timeout=5))["response_success"]
                            assert (await request(scoped_admin, "self.token.list"))["error_code"] == "forbidden"
                            assert (await request(scoped_admin, "token.list"))["error_code"] == "forbidden"
                        created = await request(alice, "self.token.create", name="alice-token", capabilities=["state.read"])
                        assert created["response_success"]
                        credential = created["data"]["credential"]
                        token_id = created["data"]["token"]["id"]
                        assert credential.startswith("ad_at_")
                        assert created["data"]["token"]["expires_at"] is None
                        assert "credential" not in created["request"]
                        assert credential not in json.dumps(await request(alice, "self.token.get", token_id=token_id))
                        assert credential not in json.dumps(await request(admin, "token.list"))
                        denied = await request(bob, "self.token.get", token_id=token_id)
                        assert denied["error_code"] == "not_found"
                        denied = await request(bob, "self.token.revoke", token_id=token_id)
                        assert denied["error_code"] == "forbidden"
                        assert (await request(alice, "self.token.capabilities.set", token_id=token_id, capabilities=["auth.manage"]))["error_code"] == "conflict"
                        assert (await request(alice, "self.token.update", token_id=token_id, name="renamed"))["data"]["name"] == "renamed"
                        admin_created = await request(admin, "token.create", user_id=bob_id, name="bob-token", capabilities=["event.listen"])
                        assert admin_created["response_success"]
                        bob_token_id = admin_created["data"]["token"]["id"]
                        assert (await request(admin, "token.get", token_id=bob_token_id))["data"]["username"] == "bob"
                        assert (await request(admin, "token.revoke", token_id=bob_token_id))["response_success"]
                        alice_survivor = (await request(alice, "self.token.create", name="survivor", capabilities=["state.read"]))["data"]["credential"]
                        bob_survivor = (await request(admin, "token.create", user_id=bob_id, name="survivor", capabilities=["state.read"]))["data"]["credential"]

                        async def cli_command(*args, user="alice", password="alice long password", extra_input=""):
                            ad.auth.rate_limiter.attempts.clear()
                            return await asyncio.to_thread(
                                subprocess.run,
                                [sys.executable, "-m", "appdaemon.adctl", "--url", base, "--interactive", "--json", "--yes", *args],
                                input=f"{user}\n{password}\n{extra_input}",
                                text=True,
                                capture_output=True,
                                timeout=30,
                            )

                        result = await cli_command("auth", "account", "show")
                        assert result.returncode == 0, result.stderr
                        assert json.loads(result.stdout)["username"] == "alice"
                        result = await cli_command("auth", "token", "create", "cli-token", "--capability", "state.read")
                        assert result.returncode == 0, result.stderr
                        cli_token = json.loads(result.stdout)
                        cli_id, cli_secret = cli_token["token"]["id"], cli_token["credential"]
                        assert result.stdout.count(cli_secret) == 1 and cli_secret not in result.stderr
                        for command in (
                            ("auth", "token", "list"),
                            ("auth", "token", "show", cli_id),
                            ("auth", "token", "update", cli_id, "renamed-cli"),
                            ("auth", "token", "capability", "set", cli_id, "--capability", "event.listen"),
                            ("auth", "token", "expiration", "set", cli_id, "--expires-at", (datetime.now(UTC) + timedelta(days=1)).isoformat()),
                            ("auth", "token", "expiration", "set", cli_id, "--never"),
                            ("auth", "token", "revoke", cli_id),
                            ("auth", "session", "list"),
                            ("auth", "session", "show", current_id),
                        ):
                            result = await cli_command(*command)
                            assert result.returncode == 0, (command, result.stderr)
                            assert cli_secret not in result.stdout + result.stderr
                            json.loads(result.stdout)
                        assert cli_secret not in caplog.text
                        result = await cli_command("auth", "session", "revoke-current")
                        assert result.returncode == 3 and "may or may not" in result.stderr
                        result = await cli_command("auth", "token", "create", "quiet-token", "--quiet")
                        assert result.returncode == 2
                        admin_cli = {"user": "admin", "password": "first long password"}
                        result = await cli_command("auth", "token", "create", "admin-cli", "--user", "bob", "--capability", "event.listen", **admin_cli)
                        assert result.returncode == 0, result.stderr
                        admin_token_id = json.loads(result.stdout)["token"]["id"]
                        for command in (
                            ("auth", "token", "list", "--all"),
                            ("auth", "token", "list", "--user", "bob"),
                            ("auth", "token", "show", admin_token_id, "--admin"),
                            ("auth", "token", "update", admin_token_id, "renamed", "--admin"),
                            ("auth", "token", "capability", "set", admin_token_id, "--admin"),
                            ("auth", "token", "expiration", "set", admin_token_id, "--never", "--admin"),
                            ("auth", "token", "revoke", admin_token_id, "--admin"),
                            ("auth", "session", "list", "--all"),
                            ("auth", "session", "list", "--user", "alice"),
                            ("auth", "session", "show", current_id, "--admin"),
                        ):
                            result = await cli_command(*command, **admin_cli)
                            assert result.returncode == 0, (command, result.stderr)
                            json.loads(result.stdout)

                        async with alice_http.ws_connect(base + "/stream") as token_ws:
                            await token_ws.send_json({"request_type": "hello", "request_id": "h", "data": {"client_name": "token", "token": credential}})
                            assert (await token_ws.receive_json(timeout=5))["response_success"]
                            assert (await request(token_ws, "account.get"))["error_code"] == "forbidden"
                            deadline = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
                            assert (await request(alice, "self.token.expiration.set", token_id=token_id, expires_at=deadline))["response_success"]
                            assert (await token_ws.receive(timeout=6)).type == aiohttp.WSMsgType.CLOSE
                        assert (await request(alice, "self.token.expiration.set", token_id=token_id, expires_at=None))["error_code"] == "invalid_argument"

                        second = await login(alice_http, "alice", "alice long password")
                        assert len([item for item in (await request(alice, "self.session.list"))["data"] if item["valid"]]) == 2
                        assert (await request(alice, "self.session.revoke_others"))["response_success"]
                        assert (await second.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                        assert (await request(bob, "account.get"))["response_success"]
                        assert (await request(alice, "self.password.change", current_password="wrong", new_password="replacement password"))["error_code"] == "invalid_argument"
                        assert (await request(alice, "self.password.change", current_password="alice long password", new_password="short", force=True))["error_code"] == "forbidden"
                        await alice.send_json(
                            {
                                "request_type": "auth_manage",
                                "request_id": "r",
                                "data": {"operation": "self.password.change", "current_password": "alice long password", "new_password": "replacement password"},
                            }
                        )
                        assert (await alice.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                        async with aiohttp.ClientSession() as token_http:
                            response = await token_http.get(base + "/api/appdaemon/state", headers={"Authorization": f"Bearer {alice_survivor}"})
                            assert response.status == 200
                        assert (await request(admin, "password.reset", user_id=bob_id, new_password="different bob password"))["response_success"]
                        assert (await bob.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                        async with aiohttp.ClientSession() as token_http:
                            response = await token_http.get(base + "/api/appdaemon/state", headers={"Authorization": f"Bearer {bob_survivor}"})
                            assert response.status == 200
                        result = await cli_command("auth", "password", "reset", "bob", **admin_cli, extra_input="bob replacement password\nbob replacement password\n")
                        assert result.returncode == 0, result.stderr
                        bob = await login(bob_http, "bob", "bob replacement password")
                        bob_session = (await request(bob, "account.get"))["data"]["current_session_id"]
                        result = await cli_command("auth", "session", "revoke", bob_session, "--admin", **admin_cli)
                        assert result.returncode == 0, result.stderr
                        assert (await bob.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                        bob = await login(bob_http, "bob", "bob replacement password")
                        result = await cli_command("auth", "session", "revoke-all", "--user", "bob", **admin_cli)
                        assert result.returncode == 0, result.stderr
                        assert (await bob.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                        second = await login(alice_http, "alice", "replacement password")
                        second_id = (await request(second, "account.get"))["data"]["current_session_id"]
                        result = await cli_command("auth", "session", "revoke", second_id, password="replacement password")
                        assert result.returncode == 0, result.stderr
                        assert (await second.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                        result = await cli_command("auth", "session", "revoke-others", password="replacement password")
                        assert result.returncode == 0, result.stderr
                        result = await cli_command("auth", "session", "revoke-all", password="replacement password")
                        assert result.returncode == 3 and "may or may not" in result.stderr
                        result = await cli_command(
                            "auth",
                            "password",
                            "change",
                            password="replacement password",
                            extra_input="replacement password\nalice final password\nalice final password\n",
                        )
                        assert result.returncode == 3 and "may or may not" in result.stderr
                        assert credential not in caplog.text
                        assert alice_survivor not in caplog.text and bob_survivor not in caplog.text
                        assert hashlib.sha256(credential.encode()).hexdigest() not in caplog.text
                        assert "$argon2id$" not in caplog.text
                        assert "replacement password" not in caplog.text
                        await admin.close()
                    await ad.stop()

                with caplog.at_level(logging.DEBUG):
                    loop.run_until_complete(exercise())
    finally:
        loop.close()
