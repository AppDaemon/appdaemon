import asyncio
import json
import os
import subprocess
import sys
from contextlib import ExitStack

import aiohttp
import pytest
from appdaemon.auth import AuthSession
from appdaemon.models.config.appdaemon import AuthConfig
from pydantic import SecretStr
from sqlalchemy import func, select

from tests.functional.test_production_managed_auth import production_main, provision, server_base


@pytest.mark.ci
@pytest.mark.functional
def test_production_management_and_interactive_cli(tmp_path, logging_obj, caplog):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def exercise() -> None:
                    base = await server_base(ad)
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                        csrf = await (await session.get(base + "/api/appdaemon/auth/csrf")).json()
                        headers = {"Origin": base, "X-CSRF-Token": csrf["csrf_token"]}
                        response = await session.post(base + "/api/appdaemon/auth/login", headers=headers, json={"username": "admin", "password": "first long password"})
                        assert response.status == 200
                        async with session.ws_connect(base + "/stream", headers={"Origin": base}) as ws:
                            await ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "test"}})
                            assert (await ws.receive_json(timeout=5))["response_success"]

                            async def request(operation, **data):
                                await ws.send_json({"request_type": "auth_manage", "request_id": "one", "data": {"operation": operation, **data}})
                                return await ws.receive_json(timeout=5)

                            secret = "another long password"
                            result = await request("user.create", username="alice", display_name="Alice", password=secret)
                            assert result["response_success"]
                            alice_id = result["data"]["id"]
                            admin_id = (await request("user.get", username="admin"))["data"]["id"]
                            administrators_id = (await request("group.get", group="Administrators"))["data"]["id"]
                            assert result["data"]["has_password"] is True
                            assert secret not in json.dumps(result)
                            assert "password_hash" not in json.dumps(result)
                            assert (await request("user.create", username="bob", display_name="Bob", password=None))["data"]["has_password"] is False
                            assert (await request("user.create", username="empty", display_name="Empty"))["error_code"] == "invalid_argument"
                            assert (await request("user.create", username="weak", display_name="Weak", password="short"))["error_code"] == "invalid_argument"
                            assert (await request("user.create", username="forced", display_name="Forced", password="short", force=True))["response_success"]
                            assert not (await request("user.create", username="alice", display_name="Duplicate", password=None))["response_success"]
                            assert (await request("user.update", user_id=alice_id, display_name="A"))["data"]["display_name"] == "A"
                            operators_id = (await request("group.create", group="operators", description="test"))["data"]["id"]
                            assert (await request("group.update", group_id=operators_id, description="new"))["data"]["description"] == "new"
                            assert (await request("group.capability.add", group_id=operators_id, capability="state.read"))["response_success"]
                            assert (await request("group.capability.add", group_id=operators_id, capability="not.real"))["error_code"] == "invalid_argument"
                            assert (await request("user.group.add", user_id=alice_id, group_id=operators_id))["data"]["capabilities"] == ["state.read"]
                            assert (await request("user.rename", user_id=alice_id, new_username="bob"))["error_code"] == "conflict"
                            assert (await request("user.rename", user_id=alice_id, new_username=" bad "))["error_code"] == "invalid_argument"
                            assert (await request("user.rename", username="alice", new_username="alicia"))["error_code"] == "invalid_argument"
                            assert (await request("user.rename", user_id=alice_id, new_username="alicia"))["data"]["id"] == alice_id
                            replacement_id = (await request("user.create", username="alice", display_name="Replacement", password=None))["data"]["id"]
                            assert (await request("user.update", user_id=alice_id, display_name="Original"))["data"]["username"] == "alicia"
                            assert (await request("user.get", username="alice"))["data"]["id"] == replacement_id
                            assert (await request("user.delete", user_id=replacement_id))["response_success"]
                            assert (await request("user.rename", user_id=alice_id, new_username="alice"))["response_success"]
                            assert (await request("group.rename", group_id=administrators_id, new_name="admins"))["error_code"] == "protected_resource"
                            assert (await request("group.rename", group_id=operators_id, new_name="readers"))["error_code"] == "conflict"
                            assert (await request("group.rename", group_id=operators_id, new_name="viewers"))["data"]["id"] == operators_id
                            replacement_group_id = (await request("group.create", group="operators", description="Replacement"))["data"]["id"]
                            assert (await request("group.update", group_id=operators_id, description="original"))["data"]["name"] == "viewers"
                            assert (await request("group.get", group="operators"))["data"]["id"] == replacement_group_id
                            assert (await request("group.delete", group_id=replacement_group_id))["response_success"]
                            assert (await request("group.rename", group_id=operators_id, new_name="operators"))["response_success"]
                            extra_id = (await request("group.create", group="extra", description="Extra"))["data"]["id"]
                            assert (await request("group.capability.add", group_id=extra_id, capability="event.listen"))["response_success"]
                            assert (await request("user.group.add", user_id=alice_id, group_id=extra_id))["data"]["capabilities"] == ["event.listen", "state.read"]
                            assert (await request("user.group.remove", user_id=alice_id, group_id=extra_id))["response_success"]
                            assert (await request("group.delete", group_id=extra_id))["response_success"]
                            assert (await request("group.get", group="operators"))["data"]["users"] == ["alice"]
                            assert (await request("user.get", username="alice"))["data"]["groups"][0]["name"] == "operators"
                            assert len((await request("user.list"))["data"]) == 4
                            assert len((await request("group.list"))["data"]) == 3
                            assert any(item["id"] == "auth.manage" for item in (await request("capability.list"))["data"])
                            assert (await request("password_policy.get"))["data"]["enabled"] is True
                            assert (await request("group.delete", group_id=administrators_id))["error_code"] == "protected_resource"
                            assert (await request("user.disable", user_id=admin_id))["error_code"] == "protected_resource"
                            assert (await request("user.delete", user_id=admin_id))["error_code"] == "protected_resource"
                            assert (await request("user.group.remove", user_id=admin_id, group_id=administrators_id))["error_code"] == "protected_resource"
                            await ad.auth.assign_group_capability((await ad.auth.get_group("readers"))["id"], "auth.manage")
                            _, token = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "admin-token", capabilities={"auth.manage"})
                            async with session.ws_connect(base + "/stream") as scoped:
                                await scoped.send_json({"request_type": "hello", "request_id": "h", "data": {"client_name": "token", "token": token}})
                                assert (await scoped.receive_json(timeout=5))["response_success"]
                                await scoped.send_json({"request_type": "auth_manage", "request_id": "x", "data": {"operation": "user.list"}})
                                assert (await scoped.receive_json(timeout=5))["error_code"] == "forbidden"
                            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as other:
                                other_csrf = await (await other.get(base + "/api/appdaemon/auth/csrf")).json()
                                other_headers = {"Origin": base, "X-CSRF-Token": other_csrf["csrf_token"]}
                                assert (await other.post(base + "/api/appdaemon/auth/login", headers=other_headers, json={"username": "bob", "password": secret})).status == 401
                                assert (await other.post(base + "/api/appdaemon/auth/login", headers=other_headers, json={"username": "alice", "password": secret})).status == 200
                                async with other.ws_connect(base + "/stream", headers={"Origin": base}) as ordinary:
                                    await ordinary.send_json({"request_type": "hello", "request_id": "h", "data": {"client_name": "ordinary"}})
                                    assert (await ordinary.receive_json(timeout=5))["response_success"]
                                    await ordinary.send_json({"request_type": "auth_manage", "request_id": "x", "data": {"operation": "user.list"}})
                                    assert (await ordinary.receive_json(timeout=5))["error_code"] == "forbidden"
                                    assert (await request("user.group.remove", user_id=alice_id, group_id=operators_id))["response_success"]
                                    assert (await ordinary.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
                                    assert (await request("user.list"))["response_success"]
                            assert (await request("group.capability.remove", group_id=operators_id, capability="state.read"))["response_success"]
                            assert (await request("group.delete", group_id=operators_id))["response_success"]
                            assert (await request("user.disable", user_id=alice_id))["data"]["enabled"] is False
                            assert (await request("user.enable", user_id=alice_id))["data"]["enabled"] is True
                            assert (await request("user.delete", user_id=alice_id))["response_success"]

                            for payload in (
                                {"username": "bob", "display_name": "wrong"},
                                {"display_name": "wrong"},
                                {"user_id": "not-a-uuid", "display_name": "wrong"},
                                {"user_id": admin_id, "username": "bob", "display_name": "wrong"},
                            ):
                                assert (await request("user.update", **payload))["error_code"] == "invalid_argument"
                            for operation, payload in (
                                ("group.update", {"group": "readers", "description": "wrong"}),
                                ("group.delete", {"group_id": "not-a-uuid"}),
                                ("user.group.add", {"user_id": admin_id}),
                                ("user.group.remove", {"user_id": admin_id, "group_id": "not-a-uuid"}),
                                ("token.create", {"username": "admin", "name": "wrong", "capabilities": []}),
                                ("session.revoke_all", {"username": "admin"}),
                                ("password.reset", {"username": "admin", "new_password": "a long password"}),
                            ):
                                assert (await request(operation, **payload))["error_code"] == "invalid_argument"
                            stale_user = (await request("user.create", username="reused", display_name="Original", password=None))["data"]["id"]
                            stale_group = (await request("group.create", group="reused-group", description="Original"))["data"]["id"]
                            assert (await request("user.delete", user_id=stale_user))["response_success"]
                            assert (await request("group.delete", group_id=stale_group))["response_success"]
                            new_user = (await request("user.create", username="reused", display_name="Replacement", password=None))["data"]["id"]
                            new_group = (await request("group.create", group="reused-group", description="Replacement"))["data"]["id"]
                            assert stale_user != new_user and stale_group != new_group
                            stale_requests = (
                                ("user.update", {"user_id": stale_user, "display_name": "wrong"}),
                                ("user.disable", {"user_id": stale_user}),
                                ("user.delete", {"user_id": stale_user}),
                                ("password.reset", {"user_id": stale_user, "new_password": "a long replacement password"}),
                                ("token.create", {"user_id": stale_user, "name": "wrong", "capabilities": []}),
                                ("session.revoke_all", {"user_id": stale_user}),
                                ("group.update", {"group_id": stale_group, "description": "wrong"}),
                                ("group.delete", {"group_id": stale_group}),
                                ("group.capability.add", {"group_id": stale_group, "capability": "state.read"}),
                                ("group.capability.remove", {"group_id": stale_group, "capability": "state.read"}),
                                ("user.group.add", {"user_id": new_user, "group_id": stale_group}),
                                ("user.group.add", {"user_id": stale_user, "group_id": new_group}),
                                ("user.group.remove", {"user_id": new_user, "group_id": stale_group}),
                            )
                            for operation, payload in stale_requests:
                                assert (await request(operation, **payload))["error_code"] == "not_found"
                            replacement = (await request("user.get", username="reused"))["data"]
                            assert replacement["id"] == new_user and replacement["display_name"] == "Replacement"
                            assert replacement["enabled"] and not replacement["has_password"] and not replacement["groups"]
                            assert (await request("group.get", group="reused-group"))["data"]["description"] == "Replacement"
                            assert (await request("group.delete", group_id=new_group))["response_success"]
                            assert (await request("user.delete", user_id=new_user))["response_success"]
                            assert secret not in caplog.text
                            assert f"user:{admin_id}" in caplog.text
                            assert "'policy_override': True" in caplog.text
                            assert "auth.management.rejected" in caplog.text

                    async with ad.storage.session() as storage_session:
                        sessions_before = await storage_session.scalar(select(func.count()).select_from(AuthSession).where(AuthSession.revoked_at.is_(None)))
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, "-m", "appdaemon.adctl", "--url", base, "--interactive", "--json", "auth", "user", "list"],
                        input="admin\nfirst long password\n",
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    assert result.returncode == 0, result.stderr
                    assert any(user["username"] == "bob" for user in json.loads(result.stdout))
                    assert "first long password" not in result.stdout + result.stderr
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, "-m", "appdaemon.adctl", "--url", base, "--interactive", "--json", "auth", "user", "create", "carol", "Carol"],
                        input="admin\nfirst long password\ncarol long password\ncarol long password\n",
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    assert result.returncode == 0, result.stderr
                    assert json.loads(result.stdout)["has_password"]
                    assert "carol long password" not in result.stdout + result.stderr
                    commands = [
                        ["auth", "user", "create", "dave", "Dave", "--passwordless"],
                        ["auth", "user", "show", "dave"],
                        ["auth", "user", "update", "dave", "David"],
                        ["auth", "user", "rename", "dave", "david"],
                        ["auth", "capability", "list"],
                        ["auth", "group", "create", "cli-group", "--description", "CLI group"],
                        ["auth", "group", "show", "cli-group"],
                        ["auth", "group", "list"],
                        ["auth", "group", "update", "cli-group", "--description", "updated"],
                        ["auth", "group", "rename", "cli-group", "cli-viewers"],
                        ["auth", "group", "capability", "add", "cli-viewers", "state.read"],
                        ["auth", "user", "group", "add", "david", "cli-viewers"],
                        ["auth", "user", "group", "remove", "david", "cli-viewers"],
                        ["auth", "group", "capability", "remove", "cli-viewers", "state.read"],
                        ["auth", "group", "delete", "cli-viewers"],
                        ["auth", "user", "disable", "david"],
                        ["auth", "user", "enable", "david"],
                        ["auth", "user", "delete", "david"],
                        ["auth", "user", "password-policy"],
                    ]
                    for command in commands:
                        ad.auth.rate_limiter.attempts.clear()
                        result = await asyncio.to_thread(
                            subprocess.run,
                            [sys.executable, "-m", "appdaemon.adctl", "--url", base, "--interactive", "--json", "--yes", *command],
                            input="admin\nfirst long password\n",
                            text=True,
                            capture_output=True,
                            timeout=30,
                        )
                        assert result.returncode == 0, (command, result.stderr)
                        json.loads(result.stdout)
                    ad.auth.rate_limiter.attempts.clear()
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, "-m", "appdaemon.adctl", "--url", base, "--interactive", "auth", "group", "list"],
                        input="admin\nfirst long password\n",
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    assert result.returncode == 0 and "Administrators" in result.stdout
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, "-m", "appdaemon.adctl", "--url", base, "--interactive", "auth", "user", "delete", "bob"],
                        input="admin\nfirst long password\nn\n",
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    assert result.returncode != 0
                    assert (await ad.auth.get_user("bob"))["username"] == "bob"
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, "-m", "appdaemon.adctl", "--url", base, "auth", "user", "list"],
                        env={**os.environ, "ADCTL_TOKEN": token},
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    assert result.returncode == 5
                    assert token not in result.stdout + result.stderr

                    stored, stored_token = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "stored-cli")
                    env = os.environ.copy()
                    for name in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_TOKEN", "ADCTL_PASSWORD", "ADCTL_COOKIE"):
                        env.pop(name, None)
                    env["XDG_CONFIG_HOME"] = str(tmp_path / "client-config")

                    async def local_cli(*args, environment=env):
                        return await asyncio.to_thread(
                            subprocess.run,
                            [sys.executable, "-m", "appdaemon.adctl", *args],
                            env=environment,
                            text=True,
                            capture_output=True,
                            timeout=30,
                        )

                    result = await local_cli("profile", "add", "default", "--url", base)
                    assert result.returncode == 0, result.stderr
                    result = await local_cli(
                        "profile", "token", "set", "--storage", "file", "--from-env",
                        environment={**env, "ADCTL_TOKEN": stored_token},
                    )
                    assert result.returncode == 0, result.stderr
                    result = await local_cli("--json", "auth", "whoami")
                    assert result.returncode == 0, result.stderr
                    assert json.loads(result.stdout)["auth_method"] == "access_token"
                    assert stored_token not in result.stdout + result.stderr
                    result = await local_cli("auth", "user", "list")
                    assert result.returncode == 5
                    assert stored_token not in result.stdout + result.stderr
                    await ad.auth.revoke_access_token(stored.id)
                    result = await local_cli("auth", "whoami")
                    assert result.returncode == 4
                    assert "Stored profile token was rejected" in result.stderr
                    assert stored_token not in result.stdout + result.stderr
                    async with ad.storage.session() as storage_session:
                        sessions_after = await storage_session.scalar(select(func.count()).select_from(AuthSession).where(AuthSession.revoked_at.is_(None)))
                    assert sessions_after == sessions_before
                    await ad.stop()

                loop.run_until_complete(exercise())
        restarted = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            restarted._cleanup_stack = stack
            with restarted.run_context(loop):
                ad = restarted.AD
                ad.start()

                async def check_restart() -> None:
                    base = await server_base(ad)
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                        csrf = await (await session.get(base + "/api/appdaemon/auth/csrf")).json()
                        response = await session.post(
                            base + "/api/appdaemon/auth/login",
                            headers={"Origin": base, "X-CSRF-Token": csrf["csrf_token"]},
                            json={"username": "carol", "password": "carol long password"},
                        )
                        assert response.status == 200
                    await ad.stop()

                loop.run_until_complete(check_restart())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_management_denies_anonymous_and_legacy_credentials(tmp_path, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        main.model.auth = AuthConfig(mode="managed", allow_legacy_password=True)
        assert main.model.http is not None
        main.model.http.password = SecretStr("legacy-secret")
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def exercise() -> None:
                    base = await server_base(ad)
                    async with aiohttp.ClientSession() as session, session.ws_connect(base + "/stream") as ws:
                        await ws.send_json({"request_type": "auth_manage", "request_id": "x", "data": {"operation": "user.list"}})
                        assert (await ws.receive_json(timeout=5))["error_code"] == "unauthorized"
                        await ws.send_json({"request_type": "hello", "request_id": "h", "data": {"client_name": "legacy", "password": "legacy-secret"}})
                        assert (await ws.receive_json(timeout=5))["response_success"]
                        await ws.send_json({"request_type": "auth_manage", "request_id": "x", "data": {"operation": "user.list"}})
                        assert (await ws.receive_json(timeout=5))["error_code"] == "forbidden"
                    await ad.stop()

                loop.run_until_complete(exercise())
    finally:
        loop.close()
