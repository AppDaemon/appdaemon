import ast
import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import appdaemon.auth as auth_module
import pytest
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.auth import AuthManager
from appdaemon.http_auth import SESSION_COOKIE, ManagedHTTPAuth
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.state import State
from appdaemon.state_feed import StateFeed
from appdaemon.storage import Storage
from appdaemon.stream.managed import ManagedADStream
from appdaemon.stream_client import AuthenticationError, StreamClient
from appdaemon.threads import Threading
from sqlalchemy import event as sqlalchemy_event

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


@asynccontextmanager
async def managed_server(tmp_path, *, legacy=False, config=None, logger=None, **stream_options):
    ad = MagicMock()
    ad.loop = asyncio.get_running_loop()
    ad.stopping = False
    ad.create_task.side_effect = lambda coroutine, **kwargs: ad.loop.create_task(coroutine, name=kwargs.get("name"))
    ad.own_task.side_effect = lambda task: task
    ad.run_in_executor = AsyncMock(side_effect=asyncio.to_thread)
    ad.storage = Storage(tmp_path)
    await ad.storage.initialize()
    ad.auth = AuthManager(ad, config=config)
    await ad.auth.initialize()
    if legacy:
        ad.auth.configure_legacy("legacy-secret", 4)
    ad.events.process_event = AsyncMock()
    ad.services.list_services.return_value = []
    ad.state.get_entity.return_value = {"sensor.example": {"state": "on"}}
    ad.state.state = {"default": {"sensor.example": {"state": "on"}}}
    ad.state._state_feed = StateFeed(logging.getLogger("test-managed-state-feed"))
    if logger is not None:
        ad.logging.get_child.return_value = logger
        ad.logging.get_access.return_value = logger
        ad.logging.get_audit.return_value = logger
    app = web.Application()
    http = ManagedHTTPAuth(ad.auth, allow_legacy_password=legacy)
    app.router.add_get("/api/appdaemon/auth/csrf", http.csrf)
    app.router.add_post("/api/appdaemon/auth/login", http.login)
    app.router.add_post("/api/appdaemon/auth/logout", http.logout)
    stream = ManagedADStream(ad, app, "ws", allow_legacy_password=legacy, **stream_options)
    try:
        async with TestClient(TestServer(app)) as client:
            yield ad.auth, stream, client
    finally:
        await ad.auth.dispose()
        await ad.storage.dispose()


def origin(client):
    return str(client.make_url("/")).rstrip("/")


async def http_login(client):
    csrf = await client.get("/api/appdaemon/auth/csrf")
    headers = {"Origin": origin(client), "X-CSRF-Token": (await csrf.json())["csrf_token"]}
    response = await client.post(
        "/api/appdaemon/auth/login",
        headers=headers,
        json={"username": "user", "password": "a long test password"},
    )
    assert response.status == 200
    return response.cookies[SESSION_COOKIE].value


async def message(socket, kind, data=None, request_id="1"):
    await socket.send_json({"request_type": kind, "request_id": request_id, "data": data or {}})
    return await socket.receive_json(timeout=5)


async def test_configuration_management_authorization_negotiation_and_save(tmp_path):
    from appdaemon.configuration import ConfigurationManagement
    from appdaemon.models.config.yaml import MainConfig

    path = tmp_path / "appdaemon.yaml"
    path.write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\nhttp: {password: private-config-fixture}\n")
    async with managed_server(tmp_path, legacy=True) as (auth, stream, client):
        ad = stream.AD
        ad.configuration_management = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
        ad.runtime_supervisor = None
        ad.shutdown_state = "running"
        administrator = await auth.create_user("configuration-admin", "Administrator", password="Admin-ADM08-Password")
        administrators = await auth.get_group("Administrators")
        await auth.add_user_to_group(administrator.id, administrators["id"])
        _, cookie = await auth.login("configuration-admin", "Admin-ADM08-Password")
        headers = {"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={cookie}"}
        async with client.ws_connect("/stream", headers=headers) as socket:
            hello = await message(socket, "hello", {"client_name": "configuration", "features": ["config_management_v1"]})
            assert "config_management_v1" in hello["data"]["features"]
            inspected = await message(socket, "config_manage", {"action": "inspect"})
            assert inspected["response_success"]
            assert "private-config-fixture" not in json.dumps(inspected)
            revision = inspected["data"]["revision"]
            request = {"expected_revision": revision, "edits": [{"path": ["http", "password"], "action": "set", "value": "replacement-config-private"}]}
            validated = await message(socket, "config_manage", {"action": "validate", **request})
            assert validated["data"]["valid"]
            assert "replacement-config-private" not in json.dumps(validated)
            assert "private-config-fixture" in path.read_text()
            saved = await message(socket, "config_manage", {"action": "save", **request})
            assert saved["data"]["saved"] and saved["data"]["pending"]
            assert "replacement-config-private" not in json.dumps(saved)
            assert "replacement-config-private" in path.read_text()
            ad.stop.assert_not_called()
            denied = await message(socket, "config_manage", {"action": "save", **request})
            assert denied["error_code"] == "conflict"
        async with client.ws_connect("/stream", headers=headers) as socket:
            hello = await message(socket, "hello", {"client_name": "unnegotiated"})
            assert "config_management_v1" not in hello["data"]["features"]
            assert (await message(socket, "config_manage", {"action": "inspect"}))["error_code"] == "unsupported"

        reader = await auth.create_user("configuration-reader", "Reader")
        _, credential = await auth.create_access_token(reader.id, "reader", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "reader", "token": credential, "features": ["config_management_v1"]})
            assert "config_management_v1" not in hello["data"]["features"]
            for action in ("inspect", "metadata", "validate", "save", "convert"):
                denied = await message(socket, "config_manage", {"action": action})
                assert denied["error_code"] == "forbidden"
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "legacy", "password": "legacy-secret", "features": ["config_management_v1"]})
            assert "config_management_v1" not in hello["data"]["features"]
            assert (await message(socket, "config_manage", {"action": "inspect"}))["error_code"] == "forbidden"


async def test_adctl_configuration_workflow_through_real_managed_stream(tmp_path, monkeypatch):
    from appdaemon.adctl import cli
    from appdaemon.configuration import ConfigurationManagement
    from appdaemon.models.config.yaml import MainConfig
    from typer.testing import CliRunner

    path = tmp_path / "appdaemon.yaml"
    original = "appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\n"
    path.write_text(original)
    async with managed_server(tmp_path) as (auth, stream, client):
        stream.AD.configuration_management = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
        stream.AD.runtime_supervisor = None
        stream.AD.shutdown_state = "running"
        administrator = await auth.create_user("cli-admin", "Administrator", password="Admin-ADM08-CLI-Password")
        administrators = await auth.get_group("Administrators")
        await auth.add_user_to_group(administrator.id, administrators["id"])
        monkeypatch.setattr(cli.typer, "prompt", lambda *args, **kwargs: "cli-admin")
        monkeypatch.setattr(cli, "secure_password_prompt", lambda *args, **kwargs: "Admin-ADM08-CLI-Password")
        runner = CliRunner()
        options = [
            "--url", str(client.make_url("/")), "--interactive", "--json",
            "--client-config-dir", str(tmp_path / "cli-profile"),
        ]

        async def command(*args):
            result = await asyncio.to_thread(runner.invoke, cli.app, [*options, "config", *args])
            assert result.exit_code == 0, result.output
            return json.loads(result.stdout)

        metadata = await command("metadata")
        assert metadata["version"] == 1
        snapshot = await command("show")
        edits = tmp_path / "edits.json"
        edits.write_text(json.dumps([{"path": ["appdaemon", "latitude"], "action": "set", "value": 5}]))
        assert (await command("validate", str(edits), "--revision", snapshot["revision"]))["valid"]
        assert path.read_text() == original
        saved = await command("save", str(edits), "--revision", snapshot["revision"])
        assert saved["pending"] and saved["saved"]
        active = await command("show", "--active")
        assert active["values"]["appdaemon.latitude"] == 0
        assert saved["values"]["appdaemon.latitude"] == 5
        stream.AD.stop.assert_not_called()


async def test_extension_stream_inspection_and_enablement_authorization(tmp_path):
    import hashlib
    from types import SimpleNamespace

    from appdaemon.extensions import ExtensionConfig, ExtensionRecord

    async with managed_server(tmp_path, legacy=True) as (auth, stream, client):
        ad = stream.AD
        ad.config_file = str(tmp_path / "appdaemon.yaml")
        (tmp_path / "appdaemon.yaml").write_text("extensions: {example: {enabled: true, secret: fixture-private}}\n")
        ad.extensions = SimpleNamespace(
            records={"example": ExtensionRecord(id="example", name="Example", version="1", status="active")},
            extension_config={"example": ExtensionConfig(enabled=True)}, discovery_failures={},
            configuration_lock=asyncio.Lock(), committed_routes={}, logger=logging.getLogger("extension-inspection"),
        )
        reader = await auth.create_user("reader", "Reader")
        group = await auth.create_group("readers", "Readers")
        await auth.assign_group_capability(group.id, "state.read")
        await auth.add_user_to_group(reader.id, group.id)
        _, credential = await auth.create_access_token(reader.id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "reader", "token": credential})
            assert "admin_extensions_inspection_v1" in hello["data"]["features"]
            inspected = await message(socket, "admin_extension_inventory")
            assert inspected["data"]["extensions"][0]["status"] == "active"
            revision = inspected["data"]["config_revision"]
            assert (await message(socket, "admin_extension_details", {"extension": "example"}))["error_code"] == "forbidden"
            assert (await message(socket, "admin_extension_enablement", {"extension": "example", "enabled": False, "config_revision": revision}))["error_code"] == "forbidden"
            assert (await message(socket, "admin_extension_inventory", {"extra": True}))["error_code"] == "invalid_argument"

        administrator = await auth.create_user("administrator", "Administrator", password="Admin-ADM33-Password")
        administrators = await auth.get_group("Administrators")
        await auth.add_user_to_group(administrator.id, administrators["id"])
        _, cookie = await auth.login("administrator", "Admin-ADM33-Password")
        async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={cookie}"}) as socket:
            await message(socket, "hello", {"client_name": "administrator"})
            inspected = await message(socket, "admin_extension_details", {"extension": "example"})
            assert inspected["response_success"]
            revision = hashlib.sha256((tmp_path / "appdaemon.yaml").read_bytes()).hexdigest()
            response = await message(socket, "admin_extension_enablement", {"extension": "example", "enabled": False, "config_revision": revision})
            assert response["data"]["configured_enabled"] is False and response["data"]["runtime_changed"] is False
            assert "fixture-private" not in json.dumps(response) and revision not in json.dumps(response)
            snapshot = (await message(socket, "admin_extension_inventory"))["data"]
            assert snapshot["extensions"][0]["status"] == "active"
            assert snapshot["extensions"][0]["restart_required"] is True
            assert "fixture-private" not in json.dumps(snapshot)
            assert (await message(socket, "admin_extension_enablement", {"extension": "admin", "enabled": False, "config_revision": snapshot["config_revision"]}))["error_code"] == "forbidden"

        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "legacy", "password": "legacy-secret"})
            assert "admin_extensions_inspection_v1" not in hello["data"]["features"]
            for request, data in (
                ("admin_extension_inventory", {}),
                ("admin_extension_details", {"extension": "example"}),
                ("admin_extension_enablement", {"extension": "example", "enabled": False, "config_revision": revision}),
            ):
                assert (await message(socket, request, data))["error_code"] == "forbidden"


async def test_scheduler_clock_is_authorized_and_distinguishes_simulated_time(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        ad = stream.AD
        ad.sched.get_now = AsyncMock(return_value=datetime(2030, 1, 1, tzinfo=UTC))
        ad.sched.realtime = True
        await auth.create_user("clock_user", "Clock user")
        await auth.create_group("clock_readers", "Clock readers")
        group_id = (await auth.get_group("clock_readers"))["id"]
        user_id = (await auth.get_user("clock_user"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, reader = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        _, denied = await auth.create_access_token(user_id, "denied", capabilities=set())

        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "clock", "token": reader})
            assert "admin_scheduler_clock_v1" in hello["data"]["features"]
            result = await message(socket, "admin_scheduler_clock")
            assert result["data"] == {
                "scheduler_time": "2030-01-01T00:00:00+00:00", "mode": "realtime", "rate": 1,
            }
            ad.sched.realtime = False
            result = await message(socket, "admin_scheduler_clock")
            assert result["data"]["mode"] == "simulated"
            assert result["data"]["rate"] is None
            assert (await message(socket, "admin_scheduler_clock", {"unexpected": True}))["error_code"] == "invalid_argument"

        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "denied", "token": denied})
            assert (await message(socket, "admin_scheduler_clock"))["error_code"] == "forbidden"


async def test_runtime_inspection_and_guarded_manual_scheduler_dispatch(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        ad = stream.AD
        app, handle, generation = "fixture_app", "a" * 32, "b" * 32
        callback_handle = "c" * 32
        def callback(**kwargs):
            return None
        entry = {
            "id": generation, "callback": callback, "timestamp": datetime(2030, 1, 1, 0, 1, tzinfo=UTC),
            "type": None, "repeat": False, "pin_app": False, "pin_thread": None, "kwargs": {"message": "fixture"},
        }
        ad.sched.schedule = {app: {handle: entry}}
        ad.sched.get_now = AsyncMock(return_value=datetime(2030, 1, 1, tzinfo=UTC))
        ad.callbacks.callbacks = {app: {callback_handle: {"id": generation, "type": "state", "namespace": "fixture"}}}
        ad.callbacks.callbacks_lock = asyncio.Lock()
        instance = object()
        live = {"generation": generation}
        ad.app_management.get_app_instance.side_effect = lambda name, ident: instance if name == app and ident == live["generation"] else None
        ad.app_management.app_config.root = {}
        dispatcher = object.__new__(Threading)
        dispatcher.AD = ad
        dispatcher.logger = MagicMock()
        dispatcher.get_state = AsyncMock(return_value="idle")
        dispatcher.check_constraint = AsyncMock(return_value=True)
        dispatcher.check_time_constraint = AsyncMock(return_value=True)
        dispatcher.check_days_constraint = AsyncMock(return_value=True)
        dispatcher.add_to_state = AsyncMock()
        dispatcher.add_to_attr = AsyncMock()
        dispatcher.select_q = MagicMock()
        ad.threading = dispatcher

        await auth.create_user("reader", "Reader")
        await auth.create_group("operators", "Operators")
        group_id = (await auth.get_group("operators"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        for capability in ("state.read", "scheduler.invoke", "callback.invoke"):
            await auth.assign_group_capability(group_id, capability)
        await auth.add_user_to_group(user_id, group_id)
        _, reader = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        operator_token, operator = await auth.create_access_token(user_id, "operator", capabilities={"state.read", "scheduler.invoke", "callback.invoke"})
        _, scheduler_only = await auth.create_access_token(user_id, "scheduler-only", capabilities={"scheduler.invoke"})

        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": reader})
            inspection = await message(socket, "admin_runtime_inspection")
            assert inspection["data"]["scheduler"][0]["remaining_seconds"] == 60
            assert inspection["data"]["callbacks"][0]["namespace"] == "fixture"
            assert inspection["data"]["callbacks"][0]["reason"] == "context_unavailable"
            identity = {"app": app, "handle": handle, "generation": generation}
            assert (await message(socket, "admin_invoke_scheduler", identity))["error_code"] == "forbidden"
            dispatcher.select_q.assert_not_called()

        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "scheduler-only", "token": scheduler_only})
            assert (await message(socket, "admin_runtime_inspection"))["error_code"] == "forbidden"
            assert (await message(socket, "admin_invoke_callback", {"app": app, "handle": callback_handle, "generation": generation}))["error_code"] == "forbidden"

        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "operator", "token": operator})
            assert "admin_runtime_inspection_v1" in hello["data"]["features"]
            identity = {"app": app, "handle": handle, "generation": generation}
            result = await message(socket, "admin_invoke_scheduler", identity)
            assert result["data"] == {"outcome": "queued", "reason": ""}
            assert dispatcher.select_q.call_args.args[0]["function"] is callback
            assert dispatcher.select_q.call_args.args[0]["kwargs"] == {"message": "fixture"}
            assert ad.sched.schedule[app][handle] is entry
            assert entry["timestamp"] == datetime(2030, 1, 1, 0, 1, tzinfo=UTC)
            assert entry["repeat"] is False
            assert entry["kwargs"] == {"message": "fixture"}
            entry["repeat"] = True
            assert (await message(socket, "admin_invoke_scheduler", identity))["data"]["outcome"] == "queued"
            assert entry["repeat"] is True
            assert entry["timestamp"] == datetime(2030, 1, 1, 0, 1, tzinfo=UTC)
            entry["repeat"] = False
            async def async_callback(**kwargs):
                return None

            dispatcher.async_worker = AsyncMock()
            entry["callback"] = async_callback
            assert (await message(socket, "admin_invoke_scheduler", identity))["data"]["outcome"] == "queued"
            await asyncio.sleep(0)
            dispatcher.async_worker.assert_awaited_once()
            ad.futures.add_future.assert_called_once()
            entry["callback"] = callback
            assert (await message(socket, "admin_invoke_callback", {**identity, "handle": callback_handle}))["data"]["reason"] == "context_unavailable"
            assert callback_handle in ad.callbacks.callbacks[app]
            assert (await message(socket, "admin_invoke_scheduler", {**identity, "callback": "arbitrary"}))["error_code"] == "invalid_argument"
            dispatcher.select_q.reset_mock()
            entry["kwargs"]["__event_handle"] = callback_handle
            assert (await message(socket, "admin_invoke_scheduler", identity))["data"]["reason"] == "internal_schedule"
            del entry["kwargs"]["__event_handle"]
            dispatcher.check_time_constraint.return_value = False
            assert (await message(socket, "admin_invoke_scheduler", identity))["data"]["outcome"] == "rejected"
            dispatcher.select_q.assert_not_called()
            dispatcher.check_time_constraint.return_value = True

            for change in ("registration", "application"):
                entered, proceed = asyncio.Event(), asyncio.Event()

                async def wait_constraint(*args, entered=entered, proceed=proceed):
                    entered.set()
                    await proceed.wait()
                    return True

                dispatcher.check_time_constraint.side_effect = wait_constraint
                pending = asyncio.create_task(message(socket, "admin_invoke_scheduler", identity))
                await entered.wait()
                if change == "registration":
                    ad.sched.schedule[app].pop(handle)
                else:
                    live["generation"] = "d" * 32
                proceed.set()
                assert (await pending)["data"]["outcome"] == "rejected"
                dispatcher.select_q.assert_not_called()
                ad.sched.schedule[app][handle] = entry
                live["generation"] = generation
            dispatcher.check_time_constraint.side_effect = None
            dispatcher.add_to_state.side_effect = RuntimeError("bookkeeping failed")
            assert (await message(socket, "admin_invoke_scheduler", identity))["data"]["outcome"] == "unknown"
            dispatcher.select_q.assert_called_once()
            dispatcher.add_to_state.side_effect = None
            dispatcher.select_q.reset_mock()

            from appdaemon.authorization import SCHEDULER_INVOKE
            from appdaemon.stream.runtime_inspection import invoke

            handler = next(item for item in stream.handlers.values() if item.client_name == "operator")
            entered, proceed = asyncio.Event(), asyncio.Event()

            async def wait_for_revocation(*args):
                entered.set()
                await proceed.wait()
                return True

            dispatcher.check_time_constraint.side_effect = wait_for_revocation
            pending = asyncio.create_task(invoke(handler, "scheduler", identity, SCHEDULER_INVOKE))
            await entered.wait()
            await auth.revoke_access_token(operator_token.id)
            proceed.set()
            assert (await pending)["outcome"] == "rejected"
            dispatcher.select_q.assert_not_called()


async def test_ordered_state_feed_authorization_delivery_and_cleanup(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        await auth.create_user("other", "Other")
        _, denied_token = await auth.create_access_token((await auth.get_user("other"))["id"], "other", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "denied", "token": denied_token})
            denied = await message(socket, "listen_state_feed", request_id="denied")
            assert denied["error_code"] == "forbidden"
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "reader", "token": token})
            assert "ordered_state_feed_v1" in hello["data"]["features"]
            snapshot = await message(socket, "listen_state_feed", request_id="feed")
            assert snapshot["data"]["state"]["default"]["sensor.example"]["state"] == "on"
            handle = snapshot["data"]["handle"]
            stream.AD.state._state_feed.publish("upsert", "default", entity_id="sensor.example", value={"state": "off"})
            update = await socket.receive_json(timeout=5)
            assert update["response_type"] == "state_feed_update"
            assert update["response_id"] == "feed"
            assert update["data"]["revision"] == snapshot["data"]["revision"] + 1
            assert update["data"]["handle"] == handle
            assert (await message(socket, "cancel_state_feed", {"handle": handle}, request_id="cancel"))["data"] is True
            assert not stream.AD.state._state_feed._subscriptions
            await message(socket, "listen_state_feed", request_id="second")
            assert len(stream.AD.state._state_feed._subscriptions) == 1
        async with asyncio.timeout(5):
            while stream.AD.state._state_feed._subscriptions:
                await asyncio.sleep(0)


async def test_external_state_snapshots_updates_and_events_hide_app_arguments(tmp_path):
    from types import SimpleNamespace

    from appdaemon.models.config import AppConfig

    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        path = tmp_path / "apps.yaml"
        path.write_text("fixture:\n  module: hello\n  class: Hello\n  credential: !secret fixture_secret\n  literal: private-literal\n")
        cfg = AppConfig.model_validate({
            "name": "fixture", "module": "hello", "class": "Hello", "config_path": path,
            "credential": "resolved-secret", "literal": "private-literal",
        })
        stream.AD.apps_enabled = True
        stream.AD.app_management = SimpleNamespace(
            app_config=SimpleNamespace(root={"fixture": cfg}),
            dependency_manager=SimpleNamespace(app_config_files={path}),
            logger=logging.getLogger(__name__),
        )
        entity = {"state": "idle", "attributes": {"args": cfg.args, "instancecallbacks": 1}}
        expected = {"module": "hello", "class": "Hello"}
        stream.AD.state.state = {"admin": {"app.fixture": entity}}
        stream.AD.state.get_entity.return_value = stream.AD.state.state
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            state = await message(socket, "get_state")
            assert "resolved-secret" not in repr(state)
            assert "private-literal" not in repr(state)
            assert state["data"]["admin"]["app.fixture"]["attributes"]["args"] == expected
            snapshot = await message(socket, "listen_state_feed", request_id="feed")
            assert "resolved-secret" not in repr(snapshot)
            assert "private-literal" not in repr(snapshot)
            assert snapshot["data"]["state"]["admin"]["app.fixture"]["attributes"]["args"] == expected
            assert snapshot["data"]["state"]["admin"]["app.fixture"]["attributes"]["instancecallbacks"] == 1
            stream.AD.state._state_feed.publish("upsert", "admin", entity_id="app.fixture", value=entity)
            update = await socket.receive_json(timeout=5)
            assert update["response_type"] == "state_feed_update"
            assert "resolved-secret" not in repr(update)
            assert "private-literal" not in repr(update)
            assert update["data"]["value"]["attributes"]["args"] == expected
            assert (await message(socket, "listen_state", {"namespace": "admin", "entity_id": "app.fixture"}))["response_success"]
            await stream.process_event({
                "namespace": "admin", "event_type": "state_changed",
                "data": {"entity_id": "app.fixture", "old_state": entity, "new_state": entity},
            })
            event = await socket.receive_json(timeout=5)
            assert "resolved-secret" not in repr(event)
            assert "private-literal" not in repr(event)
            assert event["data"]["data"]["new_state"]["attributes"]["args"] == expected
            assert entity["attributes"]["args"]["credential"] == "resolved-secret"


async def test_callback_arguments_are_redacted_for_stream_snapshots_and_subscriptions(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        user = await auth.create_user("reader", "Reader")
        group = await auth.create_group("readers", "Readers")
        await auth.assign_group_capability(group.id, "state.read")
        await auth.add_user_to_group(user.id, group.id)
        _, token = await auth.create_access_token(user.id, "reader", capabilities={"state.read"})
        entity_id = "scheduler_callback.fixture"
        entity = {"state": "active", "attributes": {"kwargs": {"message": "synthetic-credential"}}}
        stream.AD.state.state = {"admin": {entity_id: entity}}
        stream.AD.state.get_entity.return_value = stream.AD.state.state
        expected = {"message": {"type": "string"}}
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            state = await message(socket, "get_state")
            assert state["data"]["admin"][entity_id]["attributes"]["kwargs"] == expected
            snapshot = await message(socket, "listen_state_feed", request_id="feed")
            assert snapshot["data"]["state"]["admin"][entity_id]["attributes"]["kwargs"] == expected
            stream.AD.state._state_feed.publish("upsert", "admin", entity_id=entity_id, value=entity)
            update = await socket.receive_json(timeout=5)
            assert update["data"]["value"]["attributes"]["kwargs"] == expected
            assert (await message(socket, "listen_state", {"namespace": "admin", "entity_id": entity_id}))["response_success"]
            await stream.process_event({
                "namespace": "admin", "event_type": "state_changed",
                "data": {"entity_id": entity_id, "old_state": entity, "new_state": entity},
            })
            event = await socket.receive_json(timeout=5)
            assert event["data"]["data"]["new_state"]["attributes"]["kwargs"] == expected
            assert all("synthetic-credential" not in repr(item) for item in (state, snapshot, update, event))
        assert entity["attributes"]["kwargs"]["message"] == "synthetic-credential"


async def test_app_inspection_requires_managed_administrator_for_configuration(tmp_path):
    from types import SimpleNamespace

    from appdaemon.models.config import AppConfig

    async with managed_server(tmp_path, legacy=True) as (auth, stream, client):
        path = tmp_path / "apps.yaml"
        path.write_text("fixture:\n  module: hello\n  class: Hello\n  secret: !secret fixture_secret\n")
        cfg = AppConfig.model_validate({
            "name": "fixture", "module": "hello", "class": "Hello",
            "config_path": path, "secret": "resolved-secret",
        })
        stream.AD.apps_enabled = True
        stream.AD.config_dir = tmp_path
        stream.AD.app_dir = tmp_path / "apps"
        stream.AD.app_management = SimpleNamespace(
            app_config=SimpleNamespace(root={"fixture": cfg}),
            objects={},
            get_app_dependency_status=lambda _name: {"state": "clear", "blocked_by": []},
            logger=logging.getLogger(__name__),
        )
        await auth.bootstrap_administrator("user", "a long test password")
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        reader_id = (await auth.get_user("reader"))["id"]
        await auth.add_user_to_group(reader_id, (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token(reader_id, "reader", capabilities={"state.read"})
        lifecycle_request = {
            "operation_id": "a" * 32,
            "app": "fixture",
            "action": "start",
            "generation": None,
            "config_revision": cfg._lifecycle_revision,
        }
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "reader", "token": token})
            assert "admin_apps_inspection_v1" in hello["data"]["features"]
            assert "admin_app_lifecycle_v1" in hello["data"]["features"]
            assert "admin_app_dependency_status_v1" in hello["data"]["features"]
            result = await message(socket, "admin_app_inventory")
            assert result["response_success"] and result["data"][0]["name"] == "fixture"
            assert result["data"][0]["dependency_status"] == {
                "state": "clear",
                "blocked_by": [],
            }
            assert "fixture_secret" not in repr(result) and "resolved-secret" not in repr(result)
            assert (await message(socket, "admin_app_lifecycle", lifecycle_request))["error_code"] == "forbidden"
            assert (await message(socket, "admin_app_lifecycle_status", {"operation_id": "a" * 32}))["error_code"] == "forbidden"
            denied = await message(socket, "admin_app_configuration", {"app": "fixture"})
            assert not denied["response_success"] and denied["error_code"] == "forbidden"
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "legacy", "password": "legacy-secret"}))["response_success"]
            assert (await message(socket, "admin_app_lifecycle", lifecycle_request))["error_code"] == "forbidden"
            assert (await message(socket, "admin_app_lifecycle_status", {"operation_id": "a" * 32}))["error_code"] == "forbidden"
            denied = await message(socket, "admin_app_configuration", {"app": "fixture"})
            assert not denied["response_success"] and denied["error_code"] == "forbidden"
        await http_login(client)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "administrator"}))["response_success"]
            result = await message(socket, "admin_app_configuration", {"app": "fixture"})
            assert result["response_success"]
            assert result["data"]["configuration"]["secret"] == "!secret fixture_secret"
            assert "resolved-secret" not in repr(result)


async def test_admin_app_lifecycle_stream_contract_and_operation_status(tmp_path):
    from appdaemon.models.config import AppConfig
    from appdaemon.models.internal.app_management import LifecycleOperation

    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.bootstrap_administrator("user", "a long test password")
        cfg = AppConfig.model_validate({"name": "fixture", "module": "hello", "class": "Hello"})
        operation_id = "b" * 32

        class LifecycleManager:
            def __init__(self):
                self.operation = None

            async def submit_lifecycle_operation(self, app, requested, generation, revision, identifier, **callbacks):
                await callbacks["on_accepted"]()
                await callbacks["before_execute"]()
                self.operation = LifecycleOperation(
                    target=app,
                    requested=requested,
                    generation=generation,
                    config_revision=revision,
                    id=identifier,
                    status="running",
                )
                return self.operation

            def get_lifecycle_operation(self, identifier):
                return self.operation if self.operation and self.operation.id == identifier else None

        stream.AD.apps_enabled = True
        stream.AD.app_management = LifecycleManager()
        cookie = await http_login(client)
        async with client.ws_connect(
            "/stream",
            headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={cookie}"},
        ) as socket:
            hello = await message(socket, "hello", {"client_name": "administrator"})
            assert "admin_app_lifecycle_v1" in hello["data"]["features"]
            request = {
                "operation_id": operation_id,
                "app": "fixture",
                "action": "start",
                "generation": None,
                "config_revision": cfg._lifecycle_revision,
            }
            accepted = await message(socket, "admin_app_lifecycle", request)
            assert accepted["response_success"]
            assert accepted["data"] == {"accepted": True, "operation_id": operation_id}
            status = await message(
                socket,
                "admin_app_lifecycle_status",
                {"operation_id": operation_id},
            )
            assert status["response_success"]
            assert status["data"]["available"] is True
            assert status["data"]["operation"]["status"] == "running"


async def test_plugin_inventory_authorization_and_safe_runtime_status(tmp_path):
    from appdaemon.models.config.plugin import PluginConfig
    from appdaemon.plugins.hass.hassplugin import HassPlugin
    from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin

    async with managed_server(tmp_path, legacy=True) as (auth, stream, client):
        manager = stream.AD.plugins
        config_path = tmp_path / "appdaemon.yaml"
        config_path.write_text(
            "appdaemon:\n"
            "  plugins:\n"
            "    Home:\n      type: hass\n      namespace: ha\n      token: !secret token\n"
            "    Broker:\n      type: mqtt\n      namespace: mqtt\n      client_password: !secret password\n"
            "    Disabled:\n      type: mqtt\n      disable: true\n"
            "    Failed:\n      type: missing\n      namespace: failed\n"
            "    Redacted:\n      type: !secret plugin_type\n      namespace: !secret namespace\n      disable: !secret disabled\n"
        )
        stream.AD.config_file = config_path
        manager.config = {
            "Home": PluginConfig(type="hass", name="Home", namespace="ha", token="synthetic-secret"),
            "Broker": PluginConfig(type="mqtt", name="Broker", namespace="mqtt", client_password="synthetic-password"),
            "Disabled": PluginConfig(type="mqtt", name="Disabled", disable=True),
            "Failed": PluginConfig(type="missing", name="Failed", namespace="failed"),
            "Redacted": PluginConfig(type="hass", name="Redacted", namespace="synthetic-namespace"),
        }
        hass = object.__new__(HassPlugin)
        hass.connect_event = asyncio.Event()
        hass.requests_sent = 7
        hass.updates_recv = 11
        mqtt = object.__new__(MqttPlugin)
        mqtt.mqtt_client = MagicMock()
        mqtt.mqtt_client.is_connected.return_value = False
        manager.plugin_objs = {
            "ha": {"name": "Home", "object": hass, "active": True},
            "mqtt": {"name": "Broker", "object": mqtt, "active": False},
        }
        manager.plugin_meta = {"mqtt": {"sensitive": "synthetic-metadata-secret"}}
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        reader_id = (await auth.get_user("reader"))["id"]
        await auth.add_user_to_group(reader_id, group_id)
        reader_token, token = await auth.create_access_token(reader_id, "reader", capabilities={"state.read"})
        _, denied_token = await auth.create_access_token(reader_id, "denied", capabilities=set())

        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "reader", "token": token})
            assert hello["data"]["stream_version"] == 1
            assert "admin_plugins_inspection_v1" in hello["data"]["features"]
            result = await message(socket, "admin_plugin_inventory")
            assert result["response_success"]
            plugins = {item["name"]: item for item in result["data"]}
            assert set(plugins) == {"Home", "Broker", "Disabled", "Failed", "Redacted"}
            assert plugins["Home"]["connected"] is False and plugins["Home"]["started"] is None
            assert plugins["Home"]["requests_sent"] == 7 and plugins["Home"]["updates_received"] == 11
            assert plugins["Broker"]["connected"] is False and plugins["Broker"]["started"] is False
            assert plugins["Disabled"]["disabled"] and not plugins["Disabled"]["registered"]
            assert not plugins["Failed"]["disabled"] and not plugins["Failed"]["registered"]
            assert plugins["Redacted"]["type"] is None
            assert plugins["Redacted"]["namespaces"] is None
            assert plugins["Redacted"]["disabled"] is None
            assert "synthetic-" not in repr(result)
            hass.connect_event.set()
            manager.plugin_meta["ha"] = {}
            updated = await message(socket, "admin_plugin_inventory")
            home = next(item for item in updated["data"] if item["name"] == "Home")
            assert home["connected"] is True and home["started"] is True
            manager.plugin_objs["mqtt"]["active"] = True
            forced = await message(socket, "admin_plugin_inventory")
            broker = next(item for item in forced["data"] if item["name"] == "Broker")
            assert broker["connected"] is False and broker["started"] is True
            assert (await message(socket, "admin_plugin_inventory", {"extra": True}))["error_code"] == "invalid_argument"
            config_path.write_text("appdaemon:\n  plugins: !include plugins.yaml\n")
            assert (await message(socket, "admin_plugin_inventory"))["error_code"] == "unavailable"
            await auth.revoke_access_token(reader_token.id)
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE

        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "denied", "token": denied_token})
            assert (await message(socket, "admin_plugin_inventory"))["error_code"] == "forbidden"
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "legacy", "password": "legacy-secret"})
            assert (await message(socket, "admin_plugin_inventory"))["error_code"] == "forbidden"


async def test_app_configuration_not_delivered_after_session_revocation(tmp_path, monkeypatch):
    from appdaemon.stream import app_inspection

    async with managed_server(tmp_path) as (auth, _stream, client):
        await auth.bootstrap_administrator("user", "a long test password")
        cookie = await http_login(client)
        context = await auth.validate_session(cookie)
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_configuration(_ad, _data):
            started.set()
            await release.wait()
            return {"configuration": {"literal": "private-literal"}, "loaded_comparison": "unavailable"}

        monkeypatch.setattr(app_inspection, "configuration", delayed_configuration)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "administrator"}))["response_success"]
            await socket.send_json({"request_type": "admin_app_configuration", "request_id": "config", "data": {"app": "fixture"}})
            await asyncio.wait_for(started.wait(), timeout=5)
            await auth.revoke_session(context.credential_id)
            release.set()
            result = await socket.receive(timeout=5)
            assert result.type == web.WSMsgType.CLOSE
            assert "private-literal" not in repr(result.data)


async def test_ordered_state_feed_overflow_closes_connection(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            await message(socket, "listen_state_feed", request_id="feed")
            for number in range(129):
                stream.AD.state._state_feed.publish("upsert", "default", entity_id="sensor.example", value={"state": number})
            closed = await socket.receive(timeout=5)
            assert closed.type == web.WSMsgType.CLOSE
            assert closed.data == 1013
            assert closed.extra == "state_feed_resync"


async def test_ordered_state_feed_oversized_snapshot_closes_and_cleans_up(tmp_path):
    async with managed_server(tmp_path, max_outbound_bytes=4096) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        stream.AD.state.state = {"default": {"sensor.large": {"state": "x" * 8192}}}
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            await socket.send_json({"request_type": "listen_state_feed", "request_id": "feed", "data": {}})
            closed = await socket.receive(timeout=5)
            assert closed.type == web.WSMsgType.CLOSE
            assert closed.data == 1013
            assert not stream.AD.state._state_feed._subscriptions


async def test_slow_state_feed_does_not_block_another_connection(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as slow, client.ws_connect("/stream") as fast:
            await message(slow, "hello", {"client_name": "slow", "token": token})
            await message(fast, "hello", {"client_name": "fast", "token": token})
            await message(slow, "listen_state_feed", request_id="slow")
            snapshot = await message(fast, "listen_state_feed", request_id="fast")
            handler = next(item for item in stream.handlers.values() if item.client_name == "slow")
            await handler.stream.lock.acquire()
            try:
                for number in range(130):
                    stream.AD.state._state_feed.publish("upsert", "default", entity_id="sensor.example", value={"state": number})
                    update = await fast.receive_json(timeout=5)
                    assert update["data"]["revision"] == snapshot["data"]["revision"] + number + 1
                assert handler._invalidated
            finally:
                handler.stream.lock.release()
            assert (await slow.receive(timeout=5)).data == 1013
            assert len(stream.AD.state._state_feed._subscriptions) == 1


async def test_ordered_state_feed_snapshot_before_buffered_updates(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            handler = next(iter(stream.handlers.values()))
            await handler.stream.lock.acquire()
            try:
                await socket.send_json({"request_type": "listen_state_feed", "request_id": "feed", "data": {}})
                async with asyncio.timeout(5):
                    while not stream.AD.state._state_feed._subscriptions:
                        await asyncio.sleep(0)
                stream.AD.state._state_feed.publish("upsert", "default", entity_id="sensor.example", value={"state": "changed"})
            finally:
                handler.stream.lock.release()
            snapshot = await socket.receive_json(timeout=5)
            update = await socket.receive_json(timeout=5)
            assert snapshot["response_type"] == "listen_state_feed"
            assert snapshot["data"]["state"]["default"]["sensor.example"]["state"] == "on"
            assert update["data"]["revision"] == snapshot["data"]["revision"] + 1
            assert update["data"]["value"]["state"] == "changed"


async def test_ordered_state_feed_rechecks_authorization_before_delivery(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            await message(socket, "listen_state_feed", request_id="feed")
            handler = next(iter(stream.handlers.values()))
            send_str = AsyncMock(wraps=handler.stream.ws.send_str)
            handler.stream.ws.send_str = send_str
            await handler.stream.lock.acquire()
            try:
                stream.AD.state._state_feed.publish("upsert", "default", entity_id="sensor.example", value={"state": "secret"})
                await asyncio.sleep(0)
                await auth.remove_group_capability(group_id, "state.read")
                assert handler._invalidated
            finally:
                handler.stream.lock.release()
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            send_str.assert_not_awaited()


async def test_ordered_state_feed_multiple_connections_and_subscriptions(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as first, client.ws_connect("/stream") as second:
            await message(first, "hello", {"client_name": "first", "token": token})
            await message(second, "hello", {"client_name": "second", "token": token})
            first_snapshot = await message(first, "listen_state_feed", request_id="first")
            overlapping = await message(first, "listen_state_feed", request_id="overlap")
            second_snapshot = await message(second, "listen_state_feed", request_id="second")
            assert len(stream.AD.state._state_feed._subscriptions) == 3
            stream.AD.state._state_feed.publish("upsert", "default", entity_id="sensor.example", value={"state": "off"})
            first_updates = [await first.receive_json(timeout=5), await first.receive_json(timeout=5)]
            assert {item["response_id"] for item in first_updates} == {"first", "overlap"}
            assert all(item["data"]["revision"] == first_snapshot["data"]["revision"] + 1 for item in first_updates)
            assert overlapping["data"]["epoch"] == second_snapshot["data"]["epoch"]
            second_update = await second.receive_json(timeout=5)
            assert second_update["data"]["revision"] == second_snapshot["data"]["revision"] + 1


async def test_ordered_state_feed_tracks_real_state_mutations_over_websocket(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        state = object.__new__(State)
        state.AD = stream.AD
        state.AD.loop = asyncio.get_running_loop()
        state.logger = logging.getLogger("test-live-feed")
        state.state = {"default": {}, "admin": {}, "rules": {}}
        state._state_revision = 0
        state._state_revisions = {}
        state._state_feed = StateFeed(state.logger)
        state.app_added_namespaces = set()
        state.AD.config.namespaces = {}
        stream.AD.state = state
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        group_id = (await auth.get_group("readers"))["id"]
        user_id = (await auth.get_user("reader"))["id"]
        await auth.assign_group_capability(group_id, "state.read")
        await auth.add_user_to_group(user_id, group_id)
        _, token = await auth.create_access_token(user_id, "reader", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "reader", "token": token})
            snapshot = await message(socket, "listen_state_feed", request_id="feed")
            await state.add_namespace("test", "safe", False, name="example")
            await state.add_entity("test", "sensor.example", "on", {"level": 1})
            state.set_state_simple("test", "sensor.example", {"state": "off", "attributes": {"level": 2}})
            await state.remove_entity_simple("test", "sensor.example")
            await state.remove_namespace("test")
            updates = [await socket.receive_json(timeout=5) for _ in range(5)]
            assert [item["data"]["kind"] for item in updates] == ["namespace", "upsert", "upsert", "removed", "namespace_removed"]
            assert [item["data"]["revision"] for item in updates] == list(range(snapshot["data"]["revision"] + 1, snapshot["data"]["revision"] + 6))
            assert updates[2]["data"]["value"]["attributes"]["level"] == 2


async def test_admin_mutation_capabilities_and_scoped_tokens(tmp_path):
    from appdaemon.plugins.hass.hassplugin import HassPlugin

    async with managed_server(tmp_path) as (auth, stream, client):
        state = object.__new__(State)
        state.AD = stream.AD
        state.AD.loop = asyncio.get_running_loop()
        state.logger = logging.getLogger("test-mutation")
        state.state = {"default": {}, "admin": {}, "rules": {}}
        state._state_revision = 0
        state._state_revisions = {}
        state._state_feed = StateFeed(state.logger)
        state.AD.plugins.get_plugin_object.return_value = None
        state.AD.sched.get_now = AsyncMock(return_value=datetime.now(UTC))
        state.AD.tz = UTC
        stream.AD.state = state
        stream.AD.events.register_external_event.return_value.emit = AsyncMock()
        await auth.create_user("writer", "Writer")
        await auth.create_group("writers", "Writers")
        group_id = (await auth.get_group("writers"))["id"]
        user_id = (await auth.get_user("writer"))["id"]
        for capability in ("state.read", "state.write", "event.listen", "event.fire"):
            await auth.assign_group_capability(group_id, capability)
        await auth.add_user_to_group(user_id, group_id)
        _, state_token = await auth.create_access_token(user_id, "state", capabilities={"state.read", "state.write"})
        _, event_token = await auth.create_access_token(user_id, "events", capabilities={"event.listen", "event.fire"})
        _, read_token = await auth.create_access_token(user_id, "reader", capabilities={"state.read", "event.listen"})
        create = {"namespace": "default", "entity_id": "sensor.example", "expected": None,
                  "create": True, "state": None, "attributes": {"one": 1, "two": 2}, "mode": "replace"}
        fire = {"namespace": "default", "event": "example", "data": {"nested": [True, None]}}
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "read", "token": read_token})
            assert "admin_mutations_v1" in hello["data"]["features"]
            assert (await message(socket, "admin_set_state", create))["error_code"] == "forbidden"
            assert (await message(socket, "admin_remove_state", create))["error_code"] == "forbidden"
            assert (await message(socket, "admin_fire_event", fire))["error_code"] == "forbidden"
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "state", "token": state_token})
            assert (await message(socket, "admin_fire_event", fire))["error_code"] == "forbidden"
            assert (await message(socket, "admin_set_state", create))["response_success"]
            entity = state.get_entity("default", "sensor.example")
            assert entity["state"] is None
            assert entity["attributes"] == {"one": 1, "two": 2}
            async with client.ws_connect("/stream") as concurrent:
                await message(concurrent, "hello", {"client_name": "concurrent", "token": state_token})
                first = {**create, "expected": entity, "create": False, "state": "first"}
                second = {**first, "state": "second"}
                results = await asyncio.gather(message(socket, "admin_set_state", first), message(concurrent, "admin_set_state", second))
                assert sum(result["response_success"] for result in results) == 1
                assert next(result for result in results if not result["response_success"])["error_code"] == "conflict"
            entity = state.get_entity("default", "sensor.example")
            update = {**create, "expected": entity, "create": False, "state": 1,
                      "attributes": {"two": 3}, "mode": "merge"}
            assert (await message(socket, "admin_set_state", update))["response_success"]
            changed = state.get_entity("default", "sensor.example")
            assert changed["attributes"] == {"one": 1, "two": 3}
            assert (await message(socket, "admin_set_state", update))["error_code"] == "conflict"
            replace = {**update, "expected": changed, "state": None, "attributes": {}, "mode": "replace"}
            assert (await message(socket, "admin_set_state", replace))["response_success"]
            changed = state.get_entity("default", "sensor.example")
            assert changed["state"] is None and changed["attributes"] == {}
            targets = await message(socket, "admin_mutation_targets")
            assert all(not target["state_remove"] for target in targets["data"]["namespaces"])
            revision = state._state_revision
            assert (await message(socket, "admin_remove_state", {"namespace": "default", "entity_id": "sensor.example", "expected": changed}))["error_code"] == "unsupported"
            assert state.get_entity("default", "sensor.example") == changed
            assert state._state_revision == revision
            assert (await message(socket, "admin_set_state", {**create, "namespace": "admin"}))["error_code"] == "unsupported"
            plugin = object.__new__(HassPlugin)
            plugin.set_plugin_state = AsyncMock(return_value={"state": "new", "attributes": {"one": 1}})
            state.state["hass"] = {"sensor.example": {"entity_id": "sensor.example", "state": "old", "attributes": {"one": 1}}}
            state.AD.plugins.get_plugin_object.side_effect = lambda name: plugin if name == "hass" else None
            observed = state.get_entity("hass", "sensor.example")
            plugin_update = {**update, "namespace": "hass", "expected": observed}
            assert (await message(socket, "admin_set_state", plugin_update))["response_success"]
            plugin.set_plugin_state.assert_awaited_once_with("hass", "sensor.example", state=1, attributes={"one": 1, "two": 3})
            assert state.get_entity("hass", "sensor.example") == observed
            assert (await message(socket, "admin_remove_state", {"namespace": "hass", "entity_id": "sensor.example", "expected": observed}))["error_code"] == "unsupported"
            assert state.get_entity("hass", "sensor.example") == observed
            plugin.set_plugin_state.side_effect = TimeoutError()
            assert (await message(socket, "admin_set_state", plugin_update))["error_code"] == "outcome_unknown"
            await state.remove_entity_simple("default", "sensor.example")
            assert not state.entity_exists("default", "sensor.example")
        async with client.ws_connect("/stream") as socket:
            await message(socket, "hello", {"client_name": "events", "token": event_token})
            assert (await message(socket, "admin_set_state", create))["error_code"] == "forbidden"
            targets = await message(socket, "admin_event_targets")
            assert targets["response_success"]
            assert "state_changed" in targets["data"]["reserved_events"]
            assert (await message(socket, "admin_fire_event", fire))["response_success"]
            stream.AD.events.register_external_event.return_value.emit.assert_awaited_once_with(fire["data"], _raise_errors=True)
            assert (await message(socket, "admin_fire_event", {**fire, "event": "state_changed"}))["error_code"] == "unsupported"
            stream.AD.events.register_external_event.return_value.emit.side_effect = RuntimeError("failed")
            assert (await message(socket, "admin_fire_event", fire))["error_code"] == "outcome_unknown"


async def test_ui_contributions_require_auth_and_current_scoped_capabilities(tmp_path):
    from appdaemon.extensions import ExtensionManager, ExtensionManifest, ExtensionRecord, WebManifest

    async with managed_server(tmp_path) as (auth, stream, client):
        manager = ExtensionManager.__new__(ExtensionManager)
        manager.ad = stream.AD
        web_manifest = WebManifest("/example", "dist")
        navigation = manager._parse_navigation({"navigation": [
            {"id": "public", "label": "Public", "group": "Tools", "path": "/", "order": 10},
            {"id": "state", "label": "State", "group": "Tools", "path": "/state", "order": 20, "capabilities": ["state.read"]},
            {"id": "both", "label": "Both", "group": "Tools", "path": "/both", "order": 30, "capabilities": ["state.read", "logs.read"]},
        ]}, "example", web_manifest)
        configuration = manager._parse_configuration({"configuration": {"version": 1, "items": [
            {"id": "settings", "label": "Settings", "children": [
                {"id": "state", "label": "State", "path": "/state", "capabilities": ["state.read"]},
                {"id": "logs", "label": "Logs", "path": "/logs", "capabilities": ["logs.read"]},
            ]},
        ]}}, "example", web_manifest)
        manifest = ExtensionManifest(id="example", manifest_version=1, web=web_manifest, navigation=navigation, configuration=configuration)
        manager.records = {"example": ExtensionRecord(id="example", name="Example", version="1", status="active", manifest=manifest)}
        stream.AD.extensions = manager

        await auth.bootstrap_administrator("user", "a long test password")
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "logs.read")
        await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
        _, reader_token = await auth.create_access_token((await auth.get_user("reader"))["id"], "read", capabilities={"state.read", "logs.read"})
        _, admin_token = await auth.create_access_token((await auth.get_user("user"))["id"], "limited", capabilities={"state.read"})

        async with client.ws_connect("/stream") as socket:
            denied = await message(socket, "get_ui_contributions")
            assert not denied["response_success"] and denied["error_code"] == "unauthorized"
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "reader", "token": reader_token})
            assert "ui_contributions" in hello["data"]["features"]
            result = await message(socket, "get_ui_contributions")
            assert [item["id"] for item in result["data"]["navigation"]] == ["example:public", "example:state", "example:both"]
            assert [item["id"] for item in result["data"]["configuration"]["items"][0]["children"]] == ["example:logs", "example:state"]
            await auth.remove_group_capability((await auth.get_group("readers"))["id"], "logs.read")
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "reader", "token": reader_token}))["response_success"]
            result = await message(socket, "get_ui_contributions")
            assert [item["id"] for item in result["data"]["navigation"]] == ["example:public", "example:state"]
            assert [item["id"] for item in result["data"]["configuration"]["items"][0]["children"]] == ["example:state"]
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "scoped administrator", "token": admin_token}))["response_success"]
            result = await message(socket, "get_ui_contributions")
            assert [item["id"] for item in result["data"]["navigation"]] == ["example:public", "example:state"]
        await http_login(client)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "administrator"}))["response_success"]
            result = await message(socket, "get_ui_contributions")
            assert [item["id"] for item in result["data"]["navigation"]] == ["example:public", "example:state", "example:both"]
            manager.records["example"].status = "disabled"
            assert (await message(socket, "get_ui_contributions"))["data"] == {
                "navigation": [], "configuration": {"version": 1, "items": []}
            }


async def test_failed_upgrade_cleans_up_managed_handler_and_timer(tmp_path, monkeypatch):
    async with managed_server(tmp_path, max_connections=1) as (_, stream, client):
        created = []
        create_handler = stream._create_handler

        def capture_handler(handle, request):
            handler = create_handler(handle, request)
            created.append((handler, handler._handshake_timer))
            return handler

        monkeypatch.setattr(stream, "_create_handler", capture_handler)
        response = await client.get("/stream")

        assert response.status == 400
        assert not stream.handlers
        assert len(created) == 1
        handler, timer = created[0]
        assert handler._handshake_timer is None
        assert timer.cancelled()

        async with client.ws_connect("/stream"):
            assert len(stream.handlers) == 1


async def test_unauthenticated_connections_are_bounded_and_expire(tmp_path):
    async with managed_server(tmp_path, max_connections=1, handshake_timeout=0.2) as (_, stream, client):
        async with client.ws_connect("/stream") as first:
            with pytest.raises(WSServerHandshakeError) as error:
                await client.ws_connect("/stream")
            assert error.value.status == 503
            assert (await first.receive(timeout=3)).type == web.WSMsgType.CLOSE
        async with asyncio.timeout(3):
            while stream.handlers:
                await asyncio.sleep(0)
        async with client.ws_connect("/stream") as second:
            assert (await second.receive(timeout=3)).type == web.WSMsgType.CLOSE


async def test_concurrent_managed_connection_burst_respects_limit(tmp_path):
    async with managed_server(tmp_path, max_connections=1) as (_, _, client):
        async def connect():
            return await client.ws_connect("/stream")

        results = await asyncio.gather(*(connect() for _ in range(16)), return_exceptions=True)
        sockets = [result for result in results if not isinstance(result, BaseException)]
        failures = [result for result in results if isinstance(result, WSServerHandshakeError)]
        try:
            assert len(sockets) == 1
            assert len(failures) == 15 and all(error.status == 503 for error in failures)
        finally:
            for socket in sockets:
                await socket.close()


async def test_oversized_managed_response_closes_instead_of_silent_drop(tmp_path):
    async with managed_server(tmp_path, max_outbound_bytes=4096) as (auth, stream, client):
        await auth.create_user("reader", "Reader")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token((await auth.get_user("reader"))["id"], "test", capabilities={"state.read"})
        stream.AD.state.get_entity.return_value = {"sensor.large": {"state": "x" * 8192}}
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "reader", "token": token}))["response_success"]
            await socket.send_json({"request_type": "get_state", "request_id": "large", "data": {"namespace": "default"}})
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


async def test_real_http_session_websocket_identity_and_subscriptions(tmp_path, caplog):
    logger = logging.getLogger("test-managed-stream-session")
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        async with managed_server(tmp_path, logger=logger) as (auth, stream, client):
            await auth.create_user("user", "User", password="a long test password")
            await auth.create_group("listeners", "Listeners")
            await auth.assign_group_capability((await auth.get_group("listeners"))["id"], "event.listen")
            credential = await http_login(client)
            async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
                before = await message(socket, "get_services")
                assert not before["response_success"]
                hello = await message(socket, "hello", {"client_name": "browser"})
                assert hello["response_success"]
                identity = hello["data"]["auth"]
                assert (identity["username"], identity["auth_method"]) == ("user", "session")
                assert identity["capabilities"] == []
                assert credential not in json.dumps(hello)
                handler = next(iter(stream.handlers.values()))
                assert handler.auth_context.principal == f"user:{identity['user_id']}"
                await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("listeners"))["id"])
                assert handler._invalidated
                assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
                hello = await message(socket, "hello", {"client_name": "browser"})
                assert hello["response_success"]
                handler = next(handler for handler in stream.handlers.values() if handler.authed)
                subscription = await message(socket, "listen_event", {"namespace": "default", "event": "test", "handle": "sub"})
                assert subscription["response_success"]
                assert "sub" in handler.subscriptions["event"]
                again = await message(socket, "hello", {"client_name": "other", "token": "invalid"})
                assert not again["response_success"]
                assert handler.auth_context.principal == f"user:{identity['user_id']}"
                assert "sub" in handler.subscriptions["event"]
                current = await message(socket, "get_auth_context")
                identity["capabilities"] = ["event.listen"]
                assert current["data"] == identity
    assert credential not in caplog.text


async def test_user_rename_refreshes_connections_without_revoking_credentials(tmp_path, caplog):
    logger = logging.getLogger("test-managed-identity-rename")
    with caplog.at_level(logging.INFO, logger=logger.name):
        async with managed_server(tmp_path, logger=logger) as (auth, _, client):
            user = await auth.bootstrap_administrator("user", "a long test password")
            other = await auth.create_user("reader", "Reader")
            group = await auth.create_group("readers", "Readers")
            _, token = await auth.create_access_token(user.id, "token", capabilities={"state.read"})
            _, other_token = await auth.create_access_token(other.id, "other", capabilities=set())
            cookie = await http_login(client)
            async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as browser:
                hello = await message(browser, "hello", {"client_name": "browser"})
                assert "auth_management_uuid_v1" in hello["data"]["features"]
                assert hello["data"]["auth"]["principal"] == f"user:{user.id}"
                async with client.ws_connect("/stream") as other_socket:
                    assert (await message(other_socket, "hello", {"client_name": "other", "token": other_token}))["response_success"]
                    result = await message(browser, "auth_manage", {
                        "operation": "user.rename", "user_id": other.id, "new_username": "new-reader"
                    })
                    assert result["response_success"]
                    assert (await other_socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
                async with client.ws_connect("/stream") as scoped:
                    token_hello = await message(scoped, "hello", {"client_name": "token", "token": token})
                    assert not token_hello["data"]["auth"]["is_administrator"]
                    denied = await message(scoped, "auth_manage", {
                        "operation": "user.rename", "user_id": user.id, "new_username": "unauthorized"
                    })
                    assert denied["error_code"] == "forbidden"
                    group_result = await message(browser, "auth_manage", {
                        "operation": "group.rename", "group_id": group.id, "new_name": "viewers"
                    })
                    assert group_result["response_success"] and group_result["data"]["id"] == group.id
                    assert (await message(scoped, "get_auth_context"))["response_success"]
                    result = await message(browser, "auth_manage", {
                        "operation": "user.rename", "user_id": user.id, "new_username": "renamed"
                    })
                    assert result["response_success"] and result["data"]["username"] == "renamed"
                    assert (await browser.receive(timeout=5)).type == web.WSMsgType.CLOSE
                    assert (await scoped.receive(timeout=5)).type == web.WSMsgType.CLOSE
            assert await auth.validate_session(cookie) is not None
            assert await auth.validate_access_token(token) is not None
            async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as browser:
                identity = (await message(browser, "hello", {"client_name": "browser"}))["data"]["auth"]
                assert identity["username"] == "renamed"
                assert identity["principal"] == f"user:{user.id}"
                assert identity["is_administrator"]
                result = await message(browser, "auth_manage", {
                    "operation": "group.rename", "group_id": group.id, "new_name": "viewers-again"
                })
                assert result["response_success"]
                result = await message(browser, "auth_manage", {"operation": "user.disable", "user_id": user.id})
                assert result["error_code"] == "protected_resource"
            async with client.ws_connect("/stream") as scoped:
                identity = (await message(scoped, "hello", {"client_name": "token", "token": token}))["data"]["auth"]
                assert identity["username"] == "renamed"
                assert identity["capabilities"] == ["state.read"]
                assert not identity["is_administrator"]
        assert "'action': 'auth.user.renamed'" in caplog.text
        assert f"'actor_user_id': '{user.id}'" in caplog.text
        assert "'actor_username': 'user'" in caplog.text
        assert "'actor_username': 'renamed'" in caplog.text
        assert "'old_username': 'user'" in caplog.text
        assert "'new_username': 'renamed'" in caplog.text
        assert "'action': 'auth.group.renamed'" in caplog.text
        invalidations = [
            ast.literal_eval(record.getMessage().removeprefix("audit_event "))
            for record in caplog.records
            if record.getMessage().startswith("audit_event ") and "'action': 'auth.stream.invalidated'" in record.getMessage()
        ]
        other_event = next(event for event in invalidations if event["actor"] == f"user:{other.id}")
        assert other_event["metadata"]["actor_user_id"] == other.id
        assert other_event["metadata"]["actor_username"] == "new-reader"
        assert token not in caplog.text and other_token not in caplog.text and cookie not in caplog.text


@pytest.mark.parametrize("change", ["revoke", "permission", "cancel", "unavailable"])
async def test_queued_state_delivery_rechecks_authorization(tmp_path, change):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            assert (await message(socket, "listen_state", {
                "namespace": "default", "entity_id": "*", "handle": "sub"
            }))["response_success"]
            handler = next(iter(stream.handlers.values()))
            reached_send = asyncio.Event()
            original_send = handler.stream.sendclient
            send_str = AsyncMock(wraps=handler.stream.ws.send_str)
            handler.stream.ws.send_str = send_str

            async def observed_send(*args, **kwargs):
                reached_send.set()
                await original_send(*args, **kwargs)

            handler.stream.sendclient = observed_send
            await handler.stream.lock.acquire()
            delivery = asyncio.create_task(handler._event({
                "namespace": "default", "event_type": "state_changed",
                "data": {"entity_id": "sensor.example", "new_state": "on"},
            }))
            try:
                await asyncio.wait_for(reached_send.wait(), timeout=5)
                if change == "revoke":
                    await auth.revoke_access_token(token.id)
                elif change == "permission":
                    await auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read")
                    assert handler._invalidated
                    await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
                    assert handler._invalidated
                elif change == "cancel":
                    del handler.subscriptions["state"]["sub"]
                else:
                    runtime = auth._runtime
                    auth._runtime = None
            finally:
                handler.stream.lock.release()
            await asyncio.wait_for(delivery, timeout=5)
            send_str.assert_not_awaited()
            if change == "unavailable":
                auth._runtime = runtime
                assert (await message(socket, "get_state"))["response_success"]


async def test_queued_response_rechecks_permission(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            reached_send = asyncio.Event()
            original_send = handler.stream.sendclient
            send_str = AsyncMock(wraps=handler.stream.ws.send_str)
            handler.stream.ws.send_str = send_str

            async def observed_send(*args, **kwargs):
                reached_send.set()
                await original_send(*args, **kwargs)

            handler.stream.sendclient = observed_send
            await handler.stream.lock.acquire()
            response = asyncio.create_task(handler._request({"request_type": "get_state", "request_id": "pending"}))
            try:
                await asyncio.wait_for(reached_send.wait(), timeout=5)
                await auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read")
            finally:
                handler.stream.lock.release()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(response, timeout=5)
            send_str.assert_not_awaited()


async def test_transport_delivery_authorization_uses_no_sql(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_group("listeners", "Listeners")
        capabilities = {"state.read", "event.listen", "logs.read"}
        for capability in capabilities:
            await auth.assign_group_capability((await auth.get_group("listeners"))["id"], capability)
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("listeners"))["id"])
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=capabilities)
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            assert (await message(socket, "listen_state", {"namespace": "*", "entity_id": "*"}))["response_success"]
            assert (await message(socket, "listen_event", {"namespace": "*", "event": "*"}))["response_success"]
            stream.AD.events.is_classified_producer.return_value = True
            statements = []

            def count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
                statements.append(statement)

            engine = stream.AD.storage.engine.sync_engine
            sqlalchemy_event.listen(engine, "before_cursor_execute", count_sql)
            try:
                await stream.process_event({
                    "namespace": "default", "event_type": "state_changed",
                    "data": {"entity_id": "sensor.example"},
                })
                state = await socket.receive_json(timeout=5)
                await stream.process_event({"namespace": "default", "event_type": "test", "data": {}}, object())
                general = await socket.receive_json(timeout=5)
                await stream.process_event({"namespace": "admin", "event_type": "__AD_LOG_EVENT", "data": {}})
                log = await socket.receive_json(timeout=5)
            finally:
                sqlalchemy_event.remove(engine, "before_cursor_execute", count_sql)
            assert statements == []
            assert [state["response_type"], general["response_type"], log["response_type"]] == [
                "state_changed", "event", "event",
            ]


@pytest.mark.parametrize("change", ["revoke", "disable_enable", "delete"])
async def test_active_token_invalidation_is_targeted(tmp_path, change):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_user("other", "Other")
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        _, other_credential = await auth.create_access_token((await auth.get_user("other"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket, client.ws_connect("/stream") as other:
            assert (await message(socket, "hello", {"client_name": "user", "token": credential}))["response_success"]
            assert (await message(other, "hello", {"client_name": "other", "token": other_credential}))["response_success"]
            handler = next(h for h in stream.handlers.values() if h.client_name == "user")
            other_handler = next(h for h in stream.handlers.values() if h.client_name == "other")
            await auth.create_user("unrelated", "Unrelated")
            assert not handler._invalidated and not other_handler._invalidated
            if change == "revoke":
                await auth.revoke_access_token(token.id)
            elif change == "disable_enable":
                await auth.disable_user((await auth.get_user("user"))["id"])
                assert handler._invalidated
                await auth.enable_user((await auth.get_user("user"))["id"])
            else:
                await auth.delete_user((await auth.get_user("user"))["id"])
            assert handler._invalidated
            assert not handler.authed
            assert not handler.subscriptions["state"] and not handler.subscriptions["event"]
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            assert (await message(other, "get_auth_context"))["response_success"]
            assert not other_handler._invalidated


@pytest.mark.parametrize("change", ["revoke", "password", "reset"])
async def test_session_invalidation_preserves_independent_token(tmp_path, change):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        cookie = await http_login(client)
        context = await auth.validate_session(cookie)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as session_socket:
            assert (await message(session_socket, "hello", {"client_name": "browser"}))["response_success"]
            async with client.ws_connect("/stream") as token_socket:
                assert (await message(token_socket, "hello", {"client_name": "token", "token": token}))["response_success"]
                session_handler = next(h for h in stream.handlers.values() if h.client_name == "browser")
                token_handler = next(h for h in stream.handlers.values() if h.client_name == "token")
                await auth.login("user", "a long test password")
                assert not session_handler._invalidated and not token_handler._invalidated
                if change == "revoke":
                    await auth.revoke_session(context.credential_id)
                else:
                    await auth.set_password((await auth.get_user("user"))["id"], "another long test password", recovery=change == "reset")
                assert session_handler._invalidated and not token_handler._invalidated
                assert (await session_socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
                assert (await message(token_socket, "get_auth_context"))["response_success"]


async def test_idle_deadlines_are_refreshed_and_obsolete_entries_ignored(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    config = AuthConfig(session_idle_timeout=60, session_max_lifetime=200)
    async with managed_server(tmp_path, config=config) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        await http_login(client)
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "expires", capabilities=set(), expires_at=now + timedelta(seconds=60))
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as session_socket:
            assert (await message(session_socket, "hello", {"client_name": "session"}))["response_success"]
            async with client.ws_connect("/stream") as token_socket:
                assert (await message(token_socket, "hello", {"client_name": "token", "token": token}))["response_success"]
                session_handler = next(h for h in stream.handlers.values() if h.client_name == "session")
                token_handler = next(h for h in stream.handlers.values() if h.client_name == "token")
                now += timedelta(seconds=30)
                assert (await message(session_socket, "get_auth_context"))["response_success"]
                for _ in range(150):
                    stream._schedule_deadline(session_handler)
                assert len(stream._deadline_heap) <= 2 * len(stream._deadlines) + 64
                now += timedelta(seconds=30)
                stream._expire_due()
                assert token_handler._invalidated and not session_handler._invalidated
                assert (await token_socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
                now += timedelta(seconds=30)
                stream._expire_due()
                assert session_handler._invalidated
                assert (await session_socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


@pytest.mark.parametrize("max_lifetime", [0, 40])
async def test_absolute_or_infinite_session_deadline(tmp_path, monkeypatch, max_lifetime):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    config = AuthConfig(session_idle_timeout=0, session_max_lifetime=max_lifetime)
    async with managed_server(tmp_path, config=config) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        await http_login(client)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "session"}))["response_success"]
            handler = next(h for h in stream.handlers.values() if h.client_name == "session")
            now += timedelta(seconds=40)
            stream._expire_due()
            if max_lifetime:
                assert handler._invalidated
                assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            else:
                assert not handler._invalidated
                assert not stream._deadlines
                assert (await message(socket, "get_auth_context"))["response_success"]


async def test_slow_consumer_is_bounded_and_other_connection_continues(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        async with client.ws_connect("/stream") as slow, client.ws_connect("/stream") as other:
            assert (await message(slow, "hello", {"client_name": "slow", "token": token}))["response_success"]
            assert (await message(other, "hello", {"client_name": "other", "token": token}))["response_success"]
            assert (await message(slow, "listen_state", {"namespace": "*", "entity_id": "*"}))["response_success"]
            handler = next(h for h in stream.handlers.values() if h.client_name == "slow")
            started = asyncio.Event()
            original_send = handler.stream.sendclient

            async def block_delivery(*args, **kwargs):
                started.set()
                await original_send(*args, **kwargs)

            handler.stream.sendclient = block_delivery
            payload = {"namespace": "default", "event_type": "state_changed", "data": {"entity_id": "sensor.x"}}
            await handler.stream.lock.acquire()
            try:
                for _ in range(stream.MAX_PENDING_DELIVERIES):
                    await stream.process_event(payload)
                await asyncio.wait_for(started.wait(), timeout=5)
                assert len(handler._pending_deliveries) == stream.MAX_PENDING_DELIVERIES
                await stream.process_event(payload)
            finally:
                handler.stream.lock.release()
            assert handler._invalidated
            assert (await slow.receive(timeout=5)).type == web.WSMsgType.CLOSE
            assert (await message(other, "get_auth_context"))["response_success"]


async def test_revocation_does_not_wait_for_slow_transport(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_user("other", "Other")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        _, other_credential = await auth.create_access_token((await auth.get_user("other"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as slow, client.ws_connect("/stream") as other:
            assert (await message(slow, "hello", {"client_name": "slow", "token": credential}))["response_success"]
            assert (await message(other, "hello", {"client_name": "other", "token": other_credential}))["response_success"]
            assert (await message(slow, "listen_state", {"namespace": "*", "entity_id": "*"}))["response_success"]
            handler = next(h for h in stream.handlers.values() if h.client_name == "slow")
            committed, release = asyncio.Event(), asyncio.Event()
            send_str = handler.stream.ws.send_str

            async def slow_send(payload):
                await send_str(payload)
                committed.set()
                await release.wait()

            handler.stream.ws.send_str = slow_send
            await stream.process_event({
                "namespace": "default", "event_type": "state_changed", "data": {"entity_id": "sensor.x"}
            })
            await asyncio.wait_for(committed.wait(), timeout=5)
            await asyncio.wait_for(auth.revoke_access_token(token.id), timeout=5)
            assert handler._invalidated
            assert (await slow.receive_json(timeout=5))["response_type"] == "state_changed"
            assert (await slow.receive(timeout=5)).type == web.WSMsgType.CLOSE
            assert (await message(other, "get_auth_context"))["response_success"]


async def test_revocation_cancels_inflight_stream_request(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            entered, cancelled = asyncio.Event(), asyncio.Event()

            async def blocked_request(_data, _request_id):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            handler.get_state = blocked_request
            await socket.send_json({"request_type": "get_state", "request_id": "blocked", "data": {}})
            await asyncio.wait_for(entered.wait(), timeout=5)
            await asyncio.wait_for(auth.revoke_access_token(token.id), timeout=5)
            await asyncio.wait_for(cancelled.wait(), timeout=5)
            assert handler._invalidated
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


async def test_failed_runtime_recovery_closes_connections(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            publish = auth._publish_runtime_state

            async def fail_publication():
                raise RuntimeError("publication failed")

            monkeypatch.setattr(auth, "_publish_runtime_state", fail_publication)
            with pytest.raises(RuntimeError, match="publication failed"):
                await auth.create_user("other", "Other")
            await auth._recovery_task
            assert not auth.runtime_available and handler._invalidated
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            monkeypatch.setattr(auth, "_publish_runtime_state", publish)
            await auth.reload_runtime_state()


async def test_cancelled_committed_mutation_recovers_and_invalidates(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_user("other", "Other")
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        _, other_credential = await auth.create_access_token((await auth.get_user("other"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket, client.ws_connect("/stream") as other:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            assert (await message(other, "hello", {"client_name": "other", "token": other_credential}))["response_success"]
            handler = next(h for h in stream.handlers.values() if h.client_name == "client")
            other_handler = next(h for h in stream.handlers.values() if h.client_name == "other")
            entered = asyncio.Event()
            never = asyncio.Event()
            publish = auth._publish_runtime_state
            calls = 0

            async def pause_first_publication():
                nonlocal calls
                calls += 1
                if calls == 1:
                    entered.set()
                    await never.wait()
                await publish()

            monkeypatch.setattr(auth, "_publish_runtime_state", pause_first_publication)
            mutation = asyncio.create_task(auth.revoke_access_token(token.id))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not auth.runtime_available and not handler._invalidated
            mutation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await mutation
            await auth._recovery_task
            assert auth.runtime_available and handler._invalidated
            assert not other_handler._invalidated
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            assert (await message(other, "get_auth_context"))["response_success"]


async def test_cancelled_rolled_back_mutation_recovers_without_disconnect(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            entered, never = asyncio.Event(), asyncio.Event()
            audit = auth._audit

            async def pause_before_commit(session, action, **kwargs):
                if action == auth_module._AuditAction.USER_DISABLED:
                    entered.set()
                    await never.wait()
                await audit(session, action, **kwargs)

            monkeypatch.setattr(auth, "_audit", pause_before_commit)
            mutation = asyncio.create_task(auth.disable_user((await auth.get_user("user"))["id"]))
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not auth.runtime_available and not handler._invalidated
            mutation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await mutation
            await auth._recovery_task
            assert auth.runtime_available and not handler._invalidated
            assert (await message(socket, "get_auth_context"))["response_success"]


async def test_transient_publication_failure_recovers_committed_state(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            publish, calls = auth._publish_runtime_state, 0

            async def fail_twice():
                nonlocal calls
                calls += 1
                if calls <= 2:
                    raise RuntimeError("temporary publication failure")
                await publish()

            monkeypatch.setattr(auth, "_publish_runtime_state", fail_twice)
            with pytest.raises(RuntimeError, match="temporary publication failure"):
                await auth.create_user("other", "Other")
            await auth._recovery_task
            assert auth.runtime_available and calls == 3 and not handler._invalidated
            assert (await message(socket, "get_auth_context"))["response_success"]


async def test_rolled_back_mutation_does_not_invalidate_connection(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            begin = auth.storage.begin

            @asynccontextmanager
            async def failed_commit():
                async with begin() as session:
                    def reject_commit(_session):
                        raise RuntimeError("commit rejected")

                    sqlalchemy_event.listen(session.sync_session, "before_commit", reject_commit, once=True)
                    yield session

            monkeypatch.setattr(auth.storage, "begin", failed_commit)
            with pytest.raises(RuntimeError, match="commit rejected"):
                await auth.disable_user((await auth.get_user("user"))["id"])
            monkeypatch.setattr(auth.storage, "begin", begin)
            assert auth.runtime_available and not handler._invalidated
            assert (await message(socket, "get_auth_context"))["response_success"]


async def test_expiring_token_closes_idle_socket_without_polling(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token(
            (await auth.get_user("user"))["id"], "token", capabilities=set(), expires_at=datetime.now(UTC) + timedelta(seconds=1)
        )
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            assert handler._invalidated and not stream._deadlines


async def test_unrelated_permission_change_does_not_close_scoped_token(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.bootstrap_administrator("admin", "x" * 15)
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("admin"))["id"], (await auth.get_group("readers"))["id"])
        _, credential = await auth.create_access_token((await auth.get_user("admin"))["id"], "token", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "client", "token": credential})
            assert hello["response_success"] and not hello["data"]["auth"]["is_administrator"]
            handler = next(iter(stream.handlers.values()))
            await auth.assign_group_capability((await auth.get_group("readers"))["id"], "event.listen")
            assert not handler._invalidated
            assert (await message(socket, "get_state"))["response_success"]


async def test_passive_event_delivery_does_not_extend_idle_deadline(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    config = AuthConfig(session_idle_timeout=60, session_max_lifetime=0)
    async with managed_server(tmp_path, config=config) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        await auth.create_group("listeners", "Listeners")
        await auth.assign_group_capability((await auth.get_group("listeners"))["id"], "event.listen")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("listeners"))["id"])
        await http_login(client)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "session"}))["response_success"]
            assert (await message(socket, "listen_event", {"namespace": "*", "event": "*"}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            stream.AD.events.is_classified_producer.return_value = True
            now += timedelta(seconds=30)
            await stream.process_event({"namespace": "default", "event_type": "test", "data": {}}, object())
            assert (await socket.receive_json(timeout=5))["response_type"] == "event"
            now += timedelta(seconds=30)
            stream._expire_due()
            assert handler._invalidated
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


async def test_temporary_unavailability_preserves_session_deadline(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    config = AuthConfig(session_idle_timeout=60, session_max_lifetime=0)
    async with managed_server(tmp_path, config=config) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        await http_login(client)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "session"}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            deadline = stream._deadlines[handler.handle]
            activity = AsyncMock(wraps=auth.record_session_activity_by_id)
            monkeypatch.setattr(auth, "record_session_activity_by_id", activity)
            runtime = auth._runtime
            auth._runtime = None
            try:
                await handler._request({"request_type": "get_auth_context", "request_id": "unavailable"})
                stream._schedule_deadline(handler)
                assert stream._deadlines[handler.handle] == deadline
                assert not handler._invalidated
                activity.assert_not_awaited()
            finally:
                auth._runtime = runtime
            now += timedelta(seconds=60)
            stream._expire_due()
            assert handler._invalidated
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


async def test_session_activity_waiting_for_mutation_fails_closed(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        await http_login(client)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "session"}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            deadline = stream._deadlines[handler.handle]
            started = asyncio.Event()
            activity = auth.record_session_activity_by_id

            async def waiting_activity(session_id):
                started.set()
                return await activity(session_id)

            monkeypatch.setattr(auth, "record_session_activity_by_id", waiting_activity)
            await auth._security_lock.acquire()
            request = asyncio.create_task(handler._request({"request_type": "get_auth_context", "request_id": "waiting"}))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                runtime = auth._runtime
                auth._runtime = None
            finally:
                auth._security_lock.release()
            try:
                await asyncio.wait_for(request, timeout=5)
                assert not handler._invalidated
                assert stream._deadlines[handler.handle] == deadline
            finally:
                auth._runtime = runtime
            assert (await message(socket, "get_auth_context"))["response_success"]


async def test_token_permission_change_closes_connection(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            await auth.set_token_capabilities(token.id, set())
            assert handler._invalidated
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


async def test_invalidation_is_idempotent_and_shutdown_cleans_timers(tmp_path, monkeypatch):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token(
            (await auth.get_user("user"))["id"], "token", capabilities=set(), expires_at=datetime.now(UTC) + timedelta(hours=1)
        )
        audit = AsyncMock(wraps=auth.audit_stream_invalidation)
        monkeypatch.setattr(auth, "audit_stream_invalidation", audit)
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            handler._invalidate("credential_invalid")
            handler._invalidate("credential_invalid")
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
            await stream._shutdown(stream.app)
            audit.assert_awaited_once()
            assert not stream._deadlines and not stream._deadline_heap and stream._deadline_timer is None
            assert not stream._by_user and not stream._by_credential and not stream._close_tasks


async def test_auth_disposal_invalidates_active_connection(tmp_path):
    async with managed_server(tmp_path) as (auth, stream, client):
        await auth.create_user("user", "User")
        _, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        async with client.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            await auth.dispose()
            assert handler._invalidated and not stream.handlers
            assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE


async def test_failed_authentication_disconnect_cleans_registry(tmp_path):
    async with managed_server(tmp_path) as (_auth, stream, client):
        disconnected = asyncio.Event()

        async def event_processed(_namespace, data):
            if data.get("event_type") == "stream_disconnected":
                disconnected.set()

        stream.AD.events.process_event.side_effect = event_processed
        async with client.ws_connect("/stream") as socket:
            assert not (await message(socket, "hello", {"client_name": "client", "token": "invalid"}))["response_success"]
            handler = next(iter(stream.handlers.values()))
            assert not handler.authed
        await asyncio.wait_for(disconnected.wait(), timeout=5)
        assert handler._disconnected
        assert not stream.handlers and not stream._by_user and not stream._by_credential


async def test_security_closure_is_audited_without_credentials(tmp_path, caplog):
    logger = logging.getLogger("test-lifecycle-audit")
    with caplog.at_level(logging.INFO, logger=logger.name):
        async with managed_server(tmp_path, logger=logger) as (auth, _, client):
            await auth.create_user("user", "User")
            token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
            async with client.ws_connect("/stream") as socket:
                assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
                await auth.revoke_access_token(token.id)
                assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
    assert "auth.token.revoked" in caplog.text
    assert "auth.stream.invalidated" in caplog.text
    assert "credential_invalid" in caplog.text
    assert credential not in caplog.text


async def test_expiry_discovered_during_publication_is_audited(tmp_path, monkeypatch, caplog):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    logger = logging.getLogger("test-expiry-audit")
    with caplog.at_level(logging.INFO, logger=logger.name):
        async with managed_server(tmp_path, logger=logger) as (auth, _, client):
            await auth.create_user("user", "User")
            _, credential = await auth.create_access_token(
                (await auth.get_user("user"))["id"], "token", capabilities=set(), expires_at=now + timedelta(seconds=10)
            )
            async with client.ws_connect("/stream") as socket:
                assert (await message(socket, "hello", {"client_name": "client", "token": credential}))["response_success"]
                now += timedelta(seconds=10)
                await auth.create_user("other", "Other")
                assert (await socket.receive(timeout=5)).type == web.WSMsgType.CLOSE
    assert "auth.stream.invalidated" in caplog.text
    assert "credential_expired" in caplog.text
    assert credential not in caplog.text


@pytest.mark.parametrize("bad_origin", [None, "null", "https://evil.example", "http://", "http://other/path"])
async def test_cookie_auth_requires_valid_origin(tmp_path, bad_origin):
    async with managed_server(tmp_path, legacy=True) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        credential = await http_login(client)
        headers = {} if bad_origin is None else {"Origin": bad_origin}
        async with client.ws_connect("/stream", headers=headers) as socket:
            hello = await message(socket, "hello", {"client_name": "browser", "password": "legacy-secret"})
            assert not hello["response_success"]
            handler = next(iter(stream.handlers.values()))
            assert not handler.authed and handler.auth_context is None
            assert credential not in json.dumps(hello)


async def test_bearer_precedence_and_no_downgrade(tmp_path):
    async with managed_server(tmp_path, legacy=True) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        await http_login(client)
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "cli", "token": token})
            assert hello["data"]["auth"]["auth_method"] == "access_token"
            assert token not in json.dumps(hello)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            hello = await message(socket, "hello", {"client_name": "cli", "token": "invalid", "password": "legacy-secret"})
            assert not hello["response_success"]
        client.session.cookie_jar.clear()
        client.session.cookie_jar.update_cookies({SESSION_COOKIE: "invalid"}, response_url=client.make_url("/"))
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "cli", "password": "legacy-secret"})
            assert not hello["response_success"]
        client.session.cookie_jar.clear()
        async with client.ws_connect("/stream") as socket:
            hello = await message(socket, "hello", {"client_name": "legacy", "password": "legacy-secret"})
            assert hello["data"]["auth"]["principal"] == "legacy.authenticated"


@pytest.mark.parametrize("change", ["expired", "revoke", "disable", "delete"])
async def test_token_revocation_expiration_and_owner(tmp_path, change):
    async with managed_server(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User")
        expiry = datetime.now(UTC) - timedelta(seconds=1) if change == "expired" else None
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set(), expires_at=expiry)
        if change == "revoke":
            await auth.revoke_access_token(token.id)
        elif change == "disable":
            await auth.disable_user((await auth.get_user("user"))["id"])
        elif change == "delete":
            await auth.delete_user((await auth.get_user("user"))["id"])
        async with client.ws_connect("/stream") as socket:
            response = await message(socket, "hello", {"client_name": "cli", "token": credential})
            assert not response["response_success"]


@pytest.mark.parametrize("change", ["invalid", "expired", "revoke", "disable"])
async def test_invalid_session_cannot_authenticate(tmp_path, monkeypatch, change):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    async with managed_server(tmp_path, config=AuthConfig(session_idle_timeout=60, session_max_lifetime=0)) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        credential = await http_login(client)
        context = await auth.validate_session(credential)
        if change == "invalid":
            client.session.cookie_jar.clear()
            client.session.cookie_jar.update_cookies({SESSION_COOKIE: "invalid"}, response_url=client.make_url("/"))
        else:
            if change == "expired":
                now += timedelta(seconds=60)
            elif change == "revoke":
                await auth.revoke_session(context.credential_id)
            else:
                await auth.disable_user((await auth.get_user("user"))["id"])
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert not (await message(socket, "hello", {"client_name": "browser"}))["response_success"]


async def test_admin_owned_token_metadata_is_restricted(tmp_path):
    async with managed_server(tmp_path) as (auth, _, client):
        await auth.bootstrap_administrator("admin", "x" * 15)
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("admin"))["id"], (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token((await auth.get_user("admin"))["id"], "limited", capabilities={"state.read"})
        async with client.ws_connect("/stream") as socket:
            result = await message(socket, "hello", {"client_name": "cli", "token": token})
            assert result["data"]["auth"]["capabilities"] == ["state.read"]
            assert not result["data"]["auth"]["is_administrator"]


async def test_session_activity_only_for_inbound_requests(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    async with managed_server(tmp_path, config=AuthConfig(session_idle_timeout=60, session_max_lifetime=200)) as (auth, stream, client):
        await auth.create_user("user", "User", password="a long test password")
        await auth.create_group("listeners", "Listeners")
        await auth.assign_group_capability((await auth.get_group("listeners"))["id"], "event.listen")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("listeners"))["id"])
        credential = await http_login(client)
        context = await auth.validate_session(credential)
        async with client.ws_connect("/stream", headers={"Origin": origin(client)}) as socket:
            assert (await message(socket, "hello", {"client_name": "browser"}))["response_success"]
            assert (await message(socket, "listen_event", {"namespace": "default", "event": "test", "handle": "s"}))["response_success"]
            now += timedelta(seconds=30)
            stream.AD.events.is_classified_producer.return_value = True
            await stream.process_event({"namespace": "default", "event_type": "test", "data": {}}, producer=object())
            await socket.receive_json(timeout=5)
            stored = await auth.inspect_session(context.credential_id)
            assert stored["last_activity_at"].replace(tzinfo=UTC) == now - timedelta(seconds=30)
            now += timedelta(seconds=10)
            assert (await message(socket, "get_auth_context"))["response_success"]
            stored = await auth.inspect_session(context.credential_id)
            assert stored["last_activity_at"].replace(tzinfo=UTC) == now
            now += timedelta(seconds=160)
            assert not await auth.record_session_activity(credential)


async def test_malformed_rate_limited_and_unsupported_transport(tmp_path):
    async with managed_server(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        with pytest.raises(ValueError, match="WebSocket"):
            ManagedADStream(MagicMock(auth=auth), web.Application(), "sockjs")
        async with client.ws_connect("/stream") as socket:
            oversized = await message(socket, "hello", {"client_name": "client", "token": "x" * 9000})
            assert not oversized["response_success"]
            for _ in range(30):
                result = await message(socket, "hello", {"client_name": "client", "token": "invalid"})
                assert not result["response_success"]
            assert not (await message(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            assert auth.rate_limiter.inflight == 0


async def test_python_client_token_metadata_reconnect_and_capabilities(tmp_path):
    async with managed_server(tmp_path) as (auth, _, server):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        client = StreamClient(str(server.make_url("/")), token=token)
        assert client.has_capability("state.read") is None
        await client.connect()
        assert client.auth_context["username"] == "user"
        assert client.has_capability("state.read") is True
        assert client.has_capability("service.call") is False
        assert (await client.get_auth_context())["auth_method"] == "access_token"
        await client.close()
        assert client.auth_context is None
        await auth.remove_user_from_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        await client.connect()
        assert client.has_capability("state.read") is False
        await client.close()
        invalid = StreamClient(str(server.make_url("/")), token="not-a-valid-token")
        with pytest.raises(AuthenticationError):
            await invalid.connect()
        assert invalid.auth_context is None


async def test_malformed_request_type_does_not_close_managed_connection(tmp_path):
    async with managed_server(tmp_path) as (auth, _, server):
        await auth.create_user("user", "User")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        async with server.ws_connect("/stream") as socket:
            assert (await message(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            await socket.send_json({"request_type": "", "request_id": "bad"})
            response = await socket.receive_json()
            assert not response["response_success"] and response["response_error"] == "invalid request"
            assert (await message(socket, "get_auth_context", {}))["response_success"]


async def test_auth_failure_does_not_downgrade_or_log_credentials(tmp_path, caplog):
    logger = logging.getLogger("test-managed-stream-errors")
    async with managed_server(tmp_path, legacy=True, logger=logger) as (auth, stream, server):
        await auth.create_user("user", "User")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        auth.validate_access_token = AsyncMock(side_effect=RuntimeError(f"sensitive {token}"))
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            async with server.ws_connect("/stream") as socket:
                response = await message(socket, "hello", {"client_name": "client", "token": token, "password": "legacy-secret"})
                assert not response["response_success"]
                assert response["response_error"] == "Unknown authentication error"
                handler = next(iter(stream.handlers.values()))
                assert not handler.authed and handler.auth_context is None
                assert token not in json.dumps(response) and "legacy-secret" not in json.dumps(response)
        assert token not in caplog.text and "legacy-secret" not in caplog.text


async def test_stream_authentication_audit_records(tmp_path, caplog):
    logger = logging.getLogger("test-managed-stream-audit")
    with caplog.at_level(logging.INFO, logger=logger.name):
        async with managed_server(tmp_path, logger=logger) as (auth, _, server):
            await auth.create_user("user", "User", password="a long test password")
            _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
            session = await http_login(server)
            async with server.ws_connect("/stream") as socket:
                assert (await message(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            async with server.ws_connect("/stream", headers={"Origin": "https://evil.example"}) as socket:
                assert not (await message(socket, "hello", {"client_name": "browser"}))["response_success"]
            assert "'authentication_method': 'access_token'" in caplog.text
            assert "'failure_category': 'invalid_origin'" in caplog.text
            assert token not in caplog.text and session not in caplog.text


async def test_adctl_token_whoami_and_state_without_secret_output(tmp_path):
    async with managed_server(tmp_path, legacy=True) as (auth, _, server):
        await auth.create_user("user", "User")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("user"))["id"], (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities={"state.read"})
        env = os.environ.copy()
        for key in ("ADCTL_URL", "ADCTL_PROFILE", "ADCTL_COOKIE"):
            env.pop(key, None)
        env["ADCTL_TOKEN"] = token
        env["ADCTL_PASSWORD"] = "legacy-secret"

        async def run(*arguments):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "appdaemon.adctl",
                "--url",
                str(server.make_url("/")),
                "--client-config-dir",
                str(tmp_path / "profiles"),
                *arguments,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
            output = (stdout + stderr).decode()
            assert token not in output and "legacy-secret" not in output
            return process.returncode, stdout.decode(), stderr.decode()

        code, stdout, stderr = await run("auth", "whoami", "--json")
        assert code == 0, stderr
        assert json.loads(stdout)["auth_method"] == "access_token"
        code, stdout, stderr = await run("state", "list", "--json")
        assert code == 0, stderr
        assert json.loads(stdout)["sensor.example"]["state"] == "on"
        _, empty_token = await auth.create_access_token((await auth.get_user("user"))["id"], "empty", capabilities=set())
        env["ADCTL_TOKEN"] = empty_token
        code, stdout, stderr = await run("state", "list", "--json")
        assert code == 5 and stdout == "" and empty_token not in stderr
        env["ADCTL_TOKEN"] = "invalid-managed-token"
        code, stdout, stderr = await run("auth", "whoami", "--json")
        assert code == 4 and stdout == "" and "invalid-managed-token" not in stderr
        assert not (tmp_path / "profiles" / "adctl.toml").exists()


async def test_user_preferences_are_account_isolated(tmp_path):
    async with managed_server(tmp_path) as (auth, _stream, client):
        await auth.create_user("alice", "Alice", password="Alice-ADM30-Password")
        await auth.create_user("bob", "Bob", password="Bob-ADM30-Password")
        _, alice_credential = await auth.login("alice", "Alice-ADM30-Password")
        _, bob_credential = await auth.login("bob", "Bob-ADM30-Password")

        async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={alice_credential}"}) as alice_socket:
            await message(alice_socket, "hello", {"client_name": "alice"})
            set_result = await message(
                alice_socket,
                "auth_manage",
                {
                    "operation": "self.preferences.set",
                    "namespace": "admin",
                    "preferences": {"theme": "dark", "language": "en"},
                },
            )
            assert set_result["response_success"], set_result
            get_result = await message(
                alice_socket,
                "auth_manage",
                {"operation": "self.preferences.get", "namespace": "admin"},
            )
            assert get_result["data"]["theme"] == "dark"

        async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={bob_credential}"}) as bob_socket:
            await message(bob_socket, "hello", {"client_name": "bob"})
            get_result = await message(
                bob_socket,
                "auth_manage",
                {"operation": "self.preferences.get", "namespace": "admin"},
            )
            assert get_result["data"] == {}


async def test_preference_definitions_are_extension_owned_and_validated(tmp_path):
    from appdaemon.auth import PreferenceDefinition
    from appdaemon.extensions import ExtensionConfig, ExtensionContext, ExtensionRecord

    async with managed_server(tmp_path) as (auth, stream, client):
        user = await auth.create_user("reader", "Reader", password="Reader-ADM30-Password")
        _, credential = await auth.login("reader", "Reader-ADM30-Password")
        record = ExtensionRecord(id="dashboard", name="Dashboard", version="1", status="active")
        context = ExtensionContext(stream.AD, record, ExtensionConfig(), None, tmp_path)
        duplicate = ExtensionContext(stream.AD, record, ExtensionConfig(), None, tmp_path)
        admin_record = ExtensionRecord(id="admin", name="Admin", version="1", status="active")
        admin_context = ExtensionContext(stream.AD, admin_record, ExtensionConfig(), None, tmp_path)
        definitions = {"layout": PreferenceDefinition(str), "compact": PreferenceDefinition(bool)}

        with pytest.raises(ValueError, match="already registered"):
            admin_context.register_user_preferences({"theme": PreferenceDefinition(bool)})
        with pytest.raises(TypeError):
            context.register_user_preferences(definitions, namespace="admin")
        with pytest.raises(ValueError, match="Invalid preference definition"):
            context.register_user_preferences({"bad key": PreferenceDefinition(str)})
        context.register_user_preferences(definitions)
        definitions["later"] = PreferenceDefinition(str)
        with pytest.raises(ValueError, match="already registered"):
            duplicate.register_user_preferences({"layout": PreferenceDefinition(bool)})

        async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={credential}"}) as socket:
            await message(socket, "hello", {"client_name": "preference acceptance"})

            async def operation(action, namespace, **data):
                return await message(socket, "auth_manage", {"operation": f"self.preferences.{action}", "namespace": namespace, **data})

            assert (await operation("get", "unregistered"))["error_code"] == "invalid_argument"
            assert (await operation("set", "admin", preferences={"theme": "dark", "language": "en"}))["response_success"]
            rejected = await operation("set", "admin", preferences={"theme": "light", "unsupported": True})
            assert rejected["error_code"] == "invalid_argument"
            assert (await operation("get", "admin"))["data"] == {"theme": "dark", "language": "en"}
            assert (await operation("set", "admin", preferences={"background-graphics": "yes"}))["error_code"] == "invalid_argument"
            assert (await operation("set", "admin", preferences={"language": "invalid"}))["error_code"] == "invalid_argument"
            assert (await operation("set", "dashboard", preferences={"later": "value"}))["error_code"] == "invalid_argument"
            assert (await operation("set", "dashboard", preferences={"layout": "grid", "compact": True}))["response_success"]
            assert (await operation("get", "dashboard"))["data"] == {"layout": "grid", "compact": True}
            assert (await operation("get", "admin", user_id=user.id))["error_code"] == "invalid_argument"
            await context.close()
            assert (await operation("get", "dashboard"))["error_code"] == "invalid_argument"
            duplicate.register_user_preferences({"layout": PreferenceDefinition(str)})
            assert (await operation("get", "dashboard"))["data"] == {"layout": "grid"}
            await duplicate.close()
        await admin_context.close()


async def test_revoked_token_deletion_is_admin_only_and_state_checked(tmp_path):
    async with managed_server(tmp_path) as (auth, _stream, client):
        admin = await auth.create_user("admin", "Administrator", password="Admin-ADM30-Password")
        admin_group = await auth.get_group("Administrators")
        await auth.add_user_to_group(admin.id, admin_group["id"])
        reader = await auth.create_user("reader", "Reader", password="Reader-ADM30-Password")
        active_token, _active = await auth.create_access_token(reader.id, "active", capabilities=set())
        token, _credential = await auth.create_access_token(reader.id, "revoked", capabilities=set())
        await auth.revoke_access_token(token.id)

        _, reader_cookie = await auth.login("reader", "Reader-ADM30-Password")
        async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={reader_cookie}"}) as socket:
            await message(socket, "hello", {"client_name": "reader"})
            denied = await message(
                socket,
                "auth_manage",
                {"operation": "token.delete", "token_id": token.id},
            )
            assert denied["error_code"] == "forbidden", denied

        _, admin_cookie = await auth.login("admin", "Admin-ADM30-Password")
        async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={admin_cookie}"}) as socket:
            await message(socket, "hello", {"client_name": "admin"})
            active_result = await message(
                socket,
                "auth_manage",
                {"operation": "token.delete", "token_id": active_token.id},
            )
            assert active_result["error_code"] == "invalid_argument"
            deleted = await message(
                socket,
                "auth_manage",
                {"operation": "token.delete", "token_id": token.id},
            )
            assert deleted["response_success"]
            assert deleted["data"] == {"deleted": token.id}
            assert await auth.inspect_access_token(token.id) is None


async def test_revoked_token_deletion_preserves_audit_and_credential_invalidation(tmp_path, caplog):
    logger = logging.getLogger("test-token-deletion-audit")
    audit_file = tmp_path / "audit.log"
    handler = logging.FileHandler(audit_file, encoding="utf-8")
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            async with managed_server(tmp_path, logger=logger) as (auth, _, client):
                admin = await auth.create_user("admin", "Administrator", password="Admin-ADM30-Password")
                group = await auth.get_group("Administrators")
                await auth.add_user_to_group(admin.id, group["id"])
                user = await auth.create_user("reader", "Reader")
                token, credential = await auth.create_access_token(user.id, "synthetic", capabilities=set())
                assert await auth.validate_access_token(credential) is not None
                await auth.revoke_access_token(token.id)
                assert await auth.validate_access_token(credential) is None
                history = [
                    record.message for record in caplog.records
                    if token.id in record.message and ("auth.token.created" in record.message or "auth.token.revoked" in record.message)
                ]
                assert len(history) == 2
                previous_file_contents = audit_file.read_text(encoding="utf-8")
                assert all(event in previous_file_contents for event in history)
                _, cookie = await auth.login("admin", "Admin-ADM30-Password")
                async with client.ws_connect("/stream", headers={"Origin": origin(client), "Cookie": f"{SESSION_COOKIE}={cookie}"}) as socket:
                    await message(socket, "hello", {"client_name": "audit acceptance"})
                    result = await message(socket, "auth_manage", {"operation": "token.delete", "token_id": token.id})
                    assert result["response_success"], result
                assert await auth.validate_access_token(credential) is None
                assert [record.message for record in caplog.records if record.message in history] == history
                assert any(token.id in record.message and "auth.token.deleted" in record.message for record in caplog.records)
                assert audit_file.read_text(encoding="utf-8").startswith(previous_file_contents)
                assert credential not in caplog.text
    finally:
        logger.removeHandler(handler)
        handler.close()
