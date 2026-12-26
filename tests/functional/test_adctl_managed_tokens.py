import asyncio
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

import pytest
from appdaemon.adctl.profiles import ProfileStore
from appdaemon.stream_client import ConnectionError as StreamConnectionError
from appdaemon.stream_client import StreamClient

from tests.functional.test_production_managed_auth import production_main, provision, server_base

pytestmark = [pytest.mark.ci, pytest.mark.functional]


@pytest.fixture
def managed_server(tmp_path, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()
                try:
                    yield loop, ad, loop.run_until_complete(server_base(ad))
                finally:
                    loop.run_until_complete(ad.stop())
    finally:
        loop.close()


def cli_environment(tmp_path):
    env = os.environ.copy()
    for name in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_TOKEN", "ADCTL_PASSWORD", "ADCTL_COOKIE"):
        env.pop(name, None)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "client-config")
    return env


async def cli(env, *args, input_data=None):
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "appdaemon.adctl", "--json", *args],
        env=env,
        input=input_data,
        text=True,
        capture_output=True,
        timeout=30,
    )


def test_administrator_token_delegates_effective_capabilities(managed_server, tmp_path):
    loop, ad, base = managed_server

    async def exercise():
        await ad.auth.remove_user_from_group((await ad.auth.get_user("admin"))["id"], (await ad.auth.get_group("readers"))["id"])
        env = cli_environment(tmp_path)
        store = ProfileStore(tmp_path / "client-config" / "appdaemon")
        store.add("default", base)
        wanted = ["event.listen", "logs.read", "service.call", "state.read"]
        login = "admin\nfirst long password\n"
        result = await cli(env, "--interactive", "auth", "whoami", input_data=login)
        assert result.returncode == 0, result.stderr
        assert set(wanted) <= set(json.loads(result.stdout)["capabilities"])
        result = await cli(env, "--interactive", "auth", "user", "show", "admin", input_data=login)
        assert result.returncode == 0, result.stderr
        assert set(wanted) <= set(json.loads(result.stdout)["capabilities"])
        args = [item for capability in wanted for item in ("--capability", capability)]
        result = await cli(env, "--interactive", "auth", "token", "create", "delegated", *args, input_data=login)
        assert result.returncode == 0, result.stderr
        created = json.loads(result.stdout)
        assert created["token"]["effective_capabilities"] == wanted
        token = created["credential"]
        token_id = created["token"]["id"]
        wanted = sorted([*wanted, "auth.manage"])
        args = [item for capability in wanted for item in ("--capability", capability)]
        result = await cli(env, "--interactive", "auth", "token", "capability", "set", token_id, *args, input_data=login)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["effective_capabilities"] == wanted
        store.set_token("default", token, "file")
        for token_env in (env, {**env, "ADCTL_TOKEN": token}):
            result = await cli(token_env, "auth", "whoami")
            assert result.returncode == 0, result.stderr
            identity = json.loads(result.stdout)
            assert identity["is_administrator"] is False
            assert identity["capabilities"] == wanted
            result = await cli(token_env, "state", "list")
            assert result.returncode == 0, result.stderr
            result = await cli(token_env, "auth", "user", "list")
            assert result.returncode == 5
            assert "permission denied" in result.stderr.lower()

        await ad.auth.add_user_to_group((await ad.auth.get_user("admin"))["id"], (await ad.auth.get_group("readers"))["id"])
        await ad.auth.remove_user_from_group((await ad.auth.get_user("admin"))["id"], (await ad.auth.get_group("readers"))["id"])
        result = await cli(env, "auth", "whoami")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["capabilities"] == wanted
        await ad.auth.create_user("other-admin", "Other", password="other long password")
        await ad.auth.add_user_to_group((await ad.auth.get_user("other-admin"))["id"], (await ad.auth.get_group("Administrators"))["id"])
        async with StreamClient(base, token=token) as connected:
            await ad.auth.remove_user_from_group((await ad.auth.get_user("admin"))["id"], (await ad.auth.get_group("Administrators"))["id"])
            with pytest.raises(StreamConnectionError):
                await connected.get_auth_context()
        result = await cli(env, "auth", "whoami")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["capabilities"] == []
        result = await cli(env, "state", "list")
        assert result.returncode == 5
        result = await cli(
            env, "--interactive", "auth", "token", "show", token_id, "--admin",
            input_data="other-admin\nother long password\n",
        )
        assert result.returncode == 0, result.stderr
        metadata = json.loads(result.stdout)
        assert metadata["capabilities"] == wanted
        assert metadata["effective_capabilities"] == []

    loop.run_until_complete(exercise())


def test_non_administrator_delegation_tracks_capability_loss(managed_server, tmp_path):
    loop, ad, base = managed_server

    async def exercise():
        await ad.auth.create_user("reader", "Reader", password="reader long password")
        await ad.auth.add_user_to_group((await ad.auth.get_user("reader"))["id"], (await ad.auth.get_group("readers"))["id"])
        env = cli_environment(tmp_path)
        store = ProfileStore(tmp_path / "client-config" / "appdaemon")
        store.add("default", base)
        login = "reader\nreader long password\n"
        result = await cli(
            env, "--interactive", "auth", "token", "create", "reader-token",
            "--capability", "state.read", input_data=login,
        )
        assert result.returncode == 0, result.stderr
        created = json.loads(result.stdout)
        credential = created["credential"]
        token_id = created["token"]["id"]
        result = await cli(
            env, "--interactive", "auth", "token", "capability", "set", token_id,
            "--capability", "state.read", input_data=login,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["effective_capabilities"] == ["state.read"]
        result = await cli(
            env, "--interactive", "auth", "token", "capability", "set", token_id,
            "--capability", "service.call", input_data=login,
        )
        assert result.returncode == 7
        store.set_token("default", credential, "file")
        for token_env in (env, {**env, "ADCTL_TOKEN": credential}):
            result = await cli(token_env, "auth", "whoami")
            assert result.returncode == 0
            assert json.loads(result.stdout)["capabilities"] == ["state.read"]
            result = await cli(token_env, "state", "list")
            assert result.returncode == 0, result.stderr
        await ad.auth.remove_group_capability((await ad.auth.get_group("readers"))["id"], "state.read")
        for token_env in (env, {**env, "ADCTL_TOKEN": credential}):
            result = await cli(token_env, "auth", "whoami")
            assert result.returncode == 0
            assert json.loads(result.stdout)["capabilities"] == []
            result = await cli(token_env, "state", "list")
            assert result.returncode == 5
        result = await cli(env, "--interactive", "auth", "token", "show", token_id, input_data=login)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["effective_capabilities"] == []

    loop.run_until_complete(exercise())


@pytest.mark.parametrize("username", ["admin", "reader"])
def test_empty_capability_token_identity_and_authorization(managed_server, tmp_path, username):
    loop, ad, base = managed_server

    async def exercise():
        if username == "reader":
            await ad.auth.create_user("reader", "Reader")
        token, credential = await ad.auth.create_access_token((await ad.auth.get_user(username))["id"], "empty")
        metadata = await ad.auth.inspect_access_token(token.id)
        assert metadata is not None
        assert metadata["capabilities"] == [] and metadata["last_used_at"] is None
        env = cli_environment(tmp_path)
        store = ProfileStore(tmp_path / "client-config" / "appdaemon")
        store.add("default", base)
        store.set_token("default", credential, "file")
        for token_env in (env, {**env, "ADCTL_TOKEN": credential}):
            result = await cli(token_env, "auth", "whoami")
            assert result.returncode == 0, result.stderr
            identity = json.loads(result.stdout)
            assert identity["username"] == username
            assert identity["auth_method"] == "access_token"
            assert identity["capabilities"] == []
            assert identity["is_administrator"] is False
            result = await cli(token_env, "state", "list")
            assert result.returncode == 5, result.stderr
            assert "permission denied" in result.stderr.lower()
            result = await cli(token_env, "auth", "user", "list")
            assert result.returncode == 5, result.stderr
            assert credential not in result.stderr
        await ad.auth.revoke_access_token(token.id)
        result = await cli(env, "auth", "whoami")
        assert result.returncode == 4
        assert "rejected" in result.stderr.lower()
        result = await cli({**env, "ADCTL_TOKEN": credential}, "auth", "whoami")
        assert result.returncode == 4
        result = await cli({**env, "ADCTL_TOKEN": "invalid-token"}, "auth", "whoami")
        assert result.returncode == 4
        assert "invalid-token" not in result.stderr

    loop.run_until_complete(exercise())


def test_profile_token_validation_and_safe_replacement(managed_server, tmp_path):
    loop, ad, base = managed_server

    async def exercise():
        _, old = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "old")
        _, valid = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "identity-only")
        _, scoped = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "scoped", capabilities={"state.read"})
        revoked_record, revoked = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "revoked")
        await ad.auth.revoke_access_token(revoked_record.id)
        _, expired = await ad.auth.create_access_token(
            (await ad.auth.get_user("admin"))["id"], "expired", expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        env = cli_environment(tmp_path)
        store = ProfileStore(tmp_path / "client-config" / "appdaemon")
        store.add("default", base)
        store.add("named", base)
        store.set_token("default", old, "file")
        store.set_token("named", old, "file")

        for candidate in (revoked, expired, "ad_at_" + "Z" * 43):
            result = await cli({**env, "ADCTL_TOKEN": candidate}, "profile", "token", "set", "--from-env")
            assert result.returncode == 4, result.stderr
            assert "rejected or expired" in result.stderr
            assert candidate not in result.stdout + result.stderr
            assert store.token("default") == old

        result = await cli(
            {**env, "ADCTL_TOKEN": scoped}, "--url", "http://127.0.0.1:1",
            "profile", "token", "set", "--from-env",
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["identity"]["capabilities"] == ["state.read"]
        assert store.token("default") == scoped
        assert scoped not in result.stdout + result.stderr

        result = await cli(
            {**env, "ADCTL_TOKEN": valid, "ADCTL_URL": "http://127.0.0.1:1"},
            "--profile", "named", "--interactive", "profile", "token", "set", "--from-env",
        )
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)
        assert data["verified"] is True
        assert data["identity"] == {"username": "admin", "auth_method": "access_token", "capabilities": []}
        assert valid not in result.stdout + result.stderr
        assert store.token("named") == valid
        assert store.token("default") == scoped

        store.add("unreachable", "http://127.0.0.1:1")
        store.set_token("unreachable", old, "file")
        command = ("--profile", "unreachable", "profile", "token", "set", "--from-env")
        result = await cli({**env, "ADCTL_TOKEN": valid}, *command)
        assert result.returncode == 3, result.stderr
        assert store.token("unreachable") == old
        result = await cli({**env, "ADCTL_TOKEN": valid}, *command, "--no-validate")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["verified"] is False
        assert "not verified" in result.stderr
        assert store.token("unreachable") == valid
        assert valid not in result.stdout + result.stderr

    loop.run_until_complete(exercise())
