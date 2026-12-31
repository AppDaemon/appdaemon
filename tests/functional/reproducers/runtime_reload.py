"""Controlled REL-13B experiment, not a production reload implementation."""

import argparse
import ast
import asyncio
import faulthandler
import importlib.metadata
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import aiohttp
import appdaemon
import yaml
from aiohttp import web
from appdaemon.__main__ import ADMain
from appdaemon.auth import AuthManager
from appdaemon.logging import LogSubscriptionHandler
from appdaemon.models.config.yaml import MainConfig
from appdaemon.runtime import RuntimeShutdownError
from appdaemon.storage import Storage, StorageError, StorageShutdownError
from appdaemon.utils.str import str_to_dt
from pydantic import ValidationError
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[3]

APP_SOURCE = """
from pathlib import Path
from appdaemon.adapi import ADAPI

class ReloadApp(ADAPI):
    def record(self, event):
        with Path(self.args["trace"]).open("a") as stream:
            stream.write(event + ":" + self.name + "\\n")

    async def initialize(self):
        self.fixture_generation = self.AD.app_management.objects[self.name].id
        self.calls = 0
        self.timers = 0
        self.service_results = []
        self.record("app:init")
        await self.service_probe("initialize")
        await self.listen_event(self.callback, "rel13b_probe")
        await self.run_in(self.timer, 0.03)

    async def callback(self, event, data, kwargs):
        await self.service_probe("callback")
        self.calls += 1

    async def timer(self, kwargs):
        await self.service_probe("timer")
        self.timers += 1

    async def service_probe(self, phase):
        if not self.args.get("hass_dispatch"):
            return
        plugin = self.AD.plugins.get_plugin_object("fixture_plugin")
        data = {
            "app": self.name,
            "phase": phase,
            "runtime_generation": self.AD.runtime_generation,
            "plugin_generation": plugin.generation,
        }
        result = await self.call_service("light/turn_on", namespace="fixture_plugin", **data)
        assert result is not None and result["success"] and result["result"] == data, result
        self.service_results.append(data)

    async def terminate(self):
        self.record("app:term")
        with Path(self.args["trace"]).with_name("termination-generations.log").open("a") as stream:
            stream.write(self.name + ":" + self.fixture_generation + "\\n")
"""

PLUGIN_SOURCE = """
import asyncio
from pathlib import Path
from appdaemon.plugin_management import PluginBase

class FixturePlugin(PluginBase):
    def __init__(self, ad, name, config):
        super().__init__(ad, name, config)
        self.stop_requested = asyncio.Event()
        self.ended = asyncio.Event()

    async def get_complete_state(self):
        return {"sensor.fixture": {"state": self.generation, "attributes": {}}}

    async def get_updates(self):
        try:
            await self.notify_plugin_started(
                {"latitude": 0, "longitude": 0, "elevation": 0, "time_zone": "UTC"},
                await self.get_complete_state(),
            )
            self.connect_event.set()
            self.ready_event.set()
            with (self.AD.config_dir / "trace.log").open("a") as stream:
                stream.write("plugin:start\\n")
            await self.stop_requested.wait()
        finally:
            self.connect_event.clear()
            self.ready_event.clear()
            self.ended.set()

    async def stop(self):
        self.stop_requested.set()
        await self.ended.wait()
        with (self.AD.config_dir / "trace.log").open("a") as stream:
            stream.write("plugin:stop\\n")
"""

EXTENSION_SOURCE = """
import asyncio
from aiohttp import web

class FixtureExtension:
    async def initialize(self, context):
        self.context = context
        context.register_http_endpoint(
            "GET", "/extensions/rel13b-fixture/status", self.status, auth="appdaemon"
        )

    async def status(self, request):
        return web.json_response({"extension": self.context.extension_id})

    async def start(self):
        counter = self.context.storage_dir / "counter"
        value = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(value + 1))
        self.context.create_task(asyncio.Event().wait(), name="fixture extension task")
        with (self.context.config_dir / "trace.log").open("a") as stream:
            stream.write("extension:start\\n")

    async def stop(self):
        with (self.context.config_dir / "trace.log").open("a") as stream:
            stream.write("extension:stop\\n")
        if self.context.config.get("rel13b_start_during_stop"):
            ad = self.context._ad
            assert ad.stopping
            await ad.app_management.start_app("child")
            child = ad.app_management.objects.get("child")
            if child is not None and child.running:
                with (self.context.config_dir / "trace.log").open("a") as stream:
                    stream.write("extension:admitted_start_during_shutdown\\n")
            else:
                with (self.context.config_dir / "trace.log").open("a") as stream:
                    stream.write("extension:rejected_start_during_shutdown\\n")
"""


class HomeAssistantFixture:
    """Synthetic HA websocket peer; the real HASS plugin handles all dispatch."""

    def __init__(self, directory: Path, port: int) -> None:
        self.directory = directory
        self.port = port
        self.connections = 0
        self.calls: list[dict[str, Any]] = []
        self.runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/api/websocket", self.websocket)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

    async def stop(self) -> None:
        assert self.runner is not None
        await self.runner.cleanup()

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        websocket = web.WebSocketResponse()
        await websocket.prepare(request)
        self.connections += 1
        connection = self.connections
        await websocket.send_json({"type": "auth_required", "ha_version": "synthetic"})
        with (self.directory / "trace.log").open("a") as stream:
            stream.write(f"hass:connect:{connection}\n")
        try:
            async for message in websocket:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                payload = message.json()
                match payload["type"]:
                    case "auth":
                        assert payload["access_token"] == "synthetic-hass-token"
                        await websocket.send_json({"type": "auth_ok", "ha_version": "synthetic"})
                        continue
                    case "subscribe_events":
                        result = None
                    case "get_config":
                        result = {"state": "RUNNING", "latitude": 0, "longitude": 0, "elevation": 0, "time_zone": "UTC"}
                    case "get_states":
                        result = [{"entity_id": "sensor.fixture", "state": str(connection), "attributes": {}}]
                    case "get_services":
                        result = {"light": {"turn_on": {"response": {"optional": True}}}}
                    case "call_service":
                        assert payload["domain"] == "light" and payload["service"] == "turn_on"
                        result = payload["service_data"]
                        self.calls.append({"connection": connection, **result})
                    case _:
                        raise AssertionError(f"Unexpected synthetic HA request: {payload['type']}")
                await websocket.send_json({"type": "result", "id": payload["id"], "success": True, "result": result})
        finally:
            with (self.directory / "trace.log").open("a") as stream:
                stream.write(f"hass:disconnect:{connection}\n")
        return websocket


def prepare(directory, *, secret_inheritance=False, hass_dispatch=False):
    directory.mkdir(parents=True, exist_ok=True)
    apps = directory / "apps"
    apps.mkdir()
    (apps / "runtime_reload_app.py").write_text(APP_SOURCE)
    packages = directory / "fixture_packages"
    package = packages / "reload_fixture_extension"
    package.mkdir(parents=True)
    (packages / "reload_fixture_plugin.py").write_text(PLUGIN_SOURCE)
    (package / "__init__.py").write_text(EXTENSION_SOURCE)
    (package / "manifest.toml").write_text('[extension]\nid = "rel13b-fixture"\nmanifest_version = 1\n')
    distribution = packages / "rel13b_fixture-1.0.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text("Metadata-Version: 2.1\nName: rel13b-fixture\nVersion: 1.0\n")
    (distribution / "entry_points.txt").write_text("[appdaemon.extensions]\nfixture = reload_fixture_extension:FixtureExtension\n")
    (distribution / "RECORD").write_text("reload_fixture_extension/__init__.py,,\nreload_fixture_extension/manifest.toml,,\n")
    sys.path.insert(0, str(packages))
    entry_point = next(iter(importlib.metadata.PathDistribution(distribution).entry_points))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = {
        "appdaemon": {
            "latitude": 0,
            "longitude": 0,
            "elevation": 0,
            "time_zone": "UTC",
            "app_dir": str(apps),
            "total_threads": 2,
            "threadpool_workers": 2,
            "utility_delay": 0.05,
            "admin_delay": 0.05,
            "namespaces": {"persistent": {"persist": True, "writeback": "safe"}},
            "plugins": {
                "fixture": {
                    "type": "fixture",
                    "namespace": "fixture_plugin",
                    "plugin_module": "reload_fixture_plugin",
                    "plugin_class": "FixturePlugin",
                }
            },
        },
        "auth": {"mode": "managed"},
        "http": {"url": f"http://127.0.0.1:{port}", "transport": "ws"},
        "api": {},
        "extensions": {"rel13b-fixture": {"enabled": True}},
    }
    if secret_inheritance:
        secrets = directory / "secrets-first.yaml"
        secrets.write_text("shared: synthetic-generation-0\n")
        config["secrets"] = str(secrets)
    if hass_dispatch:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            hass_port = listener.getsockname()[1]
        config["appdaemon"]["plugins"]["fixture"] = {
            "type": "hass",
            "namespace": "fixture_plugin",
            "ha_url": f"http://127.0.0.1:{hass_port}",
            "token": "synthetic-hass-token",
            "enable_started_event": False,
            "services_sleep_time": 3600,
            "config_sleep_time": 3600,
        }
    (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
    app_config = {
        name: {
            "module": "runtime_reload_app",
            "class": "ReloadApp",
            "trace": str(directory / "trace.log"),
            **({"dependencies": ["root"]} if name == "child" else {}),
        }
        for name in ("root", "child")
    }
    if secret_inheritance:
        apps = apps / "nested"
        apps.mkdir()
        for cfg in app_config.values():
            cfg["credential"] = "!secret shared"
    if hass_dispatch:
        for cfg in app_config.values():
            cfg["hass_dispatch"] = True
            cfg["plugin_dependencies"] = ["fixture"]
    (apps / "apps.yaml").write_text(yaml.safe_dump(app_config).replace("'!secret shared'", "!secret shared"))
    return entry_point, port


async def provision(directory):
    storage = Storage(directory)
    auth = AuthManager(storage, runtime_lifecycle=False)
    try:
        await storage.initialize()
        await auth.initialize()
        await auth.bootstrap_administrator("fixture", "isolated fixture long password")
    finally:
        await auth.dispose()
        await storage.dispose()


def cli_args(directory):
    return argparse.Namespace(
        config=str(directory),
        configfile=None,
        pidfile=None,
        debug=None,
        moduledebug=None,
        write_toml=False,
        timewarp=None,
        starttime=None,
        endtime=None,
        profiledash=False,
    )


def handlers(ad):
    return [(logger, handler) for logger in {cfg["logger"] for cfg in ad.logging.config.values()} for handler in logger.handlers if isinstance(handler, LogSubscriptionHandler) and handler.AD is ad]


def snapshot(ad, baseline_tasks, baseline_threads):
    process_executor = getattr(ad.loop, "_default_executor", None)
    process_threads = set() if process_executor is None else process_executor._threads
    return {
        "tasks": sorted(t.get_name() for t in asyncio.all_tasks(ad.loop) - baseline_tasks if not t.done()),
        "threads": sorted(t.name for t in threading.enumerate() if t not in baseline_threads and t not in process_threads),
        "process_executor_threads": len(process_threads),
        "handlers": len(handlers(ad)),
        "listener": ad.http.runner is not None or ad.http.site is not None,
        "storage_engine": ad.storage.engine is not None,
        "database_ownership": ad._database_ownership._file is not None,
        "extension_instances": len(ad.extensions.active_instances),
        "app_callbacks": sum(len(ad.callbacks.callbacks.get(name, {})) for name in ("root", "child")),
        "app_generations_running": [name for name in ("root", "child") if (managed := ad.app_management.objects.get(name)) is not None and managed.running],
        "fds": len(list(Path("/proc/self/fd").iterdir())),
    }


async def hold_websocket(state, port, *, administrator=False):
    client = aiohttp.ClientSession()
    base = f"http://127.0.0.1:{port}"
    headers = {"Cookie": "ad_session=" + state["session"], "Origin": base} if administrator else {}
    websocket = await client.ws_connect(base + "/stream", headers=headers)
    await websocket.send_json(
        {
            "request_type": "hello",
            "request_id": "hello",
            "data": {"client_name": "reload-proof-held", **({} if administrator else {"token": state["token"]})},
        }
    )
    hello = await websocket.receive_json(timeout=5)
    assert hello["response_success"]
    state["hello"] = hello["data"]
    assert not websocket.closed
    return client, websocket


async def management_request(state, port, request_type, data):
    client, websocket = await hold_websocket(state, port, administrator=True)
    try:
        await websocket.send_json({"request_type": request_type, "request_id": uuid4().hex, "data": data})
        return await websocket.receive_json(timeout=5)
    finally:
        await client.close()


async def submit_runtime_reload(supervisor, ad, state, port, api):
    if not api:
        return supervisor.request_reload(expected_runtime=ad)
    client, websocket = await hold_websocket(state, port, administrator=True)
    retained = False
    try:
        hello = state["hello"]
        assert "admin_runtime_reload_v1" in hello["features"]
        assert hello["runtime"] == supervisor.metadata()
        operation_id = uuid4().hex
        payload = {key: hello["runtime"][key] for key in ("generation", "process_id")}
        payload["operation_id"] = operation_id
        await websocket.send_json({"request_type": "admin_runtime_reload", "request_id": operation_id, "data": payload})
        ack = await websocket.receive_json(timeout=5)
        assert ack["response_success"] and ack["data"] == {"accepted": True, "operation_id": operation_id}, ack
        operation = supervisor._operation
        assert operation.id == operation_id
        state["api_connection"] = (client, websocket, payload)
        retained = True
        return operation
    finally:
        if not retained:
            await client.close()


async def reconcile_runtime_reload(supervisor, operation, state, port, row):
    client, websocket, payload = state.pop("api_connection")
    try:
        if operation.status != "rejected":
            message = await websocket.receive(timeout=5)
            assert message.type == aiohttp.WSMsgType.CLOSE and message.data == 1001
            row["initiating_websocket_close_code"] = message.data
    finally:
        await client.close()
    row["ack_received"] = True
    if supervisor.state == "running":
        response = await management_request(state, port, "admin_runtime_reload_status", {"operation_id": operation.id})
        assert response["response_success"], response
        assert response["data"]["operation"]["status"] == operation.status
        assert response["data"]["operation"]["process_id"] == supervisor.process_id
        row["reconciled"] = response["data"]
        duplicate = await management_request(state, port, "admin_runtime_reload", payload)
        assert duplicate["response_success"] and duplicate["data"]["operation_id"] == operation.id
        assert supervisor._operation is operation and operation._completion.done()
        row["duplicate_did_not_replay"] = True
    else:
        record = supervisor.journal.get(operation.id)
        assert record.status == operation.status
        row["durable_terminal_record"] = record.public_data()
        row["reconciliation_limitation"] = "No operational runtime HTTP endpoint; protected journal is authoritative until operator recovery"


async def exercise_management_security(supervisor, ad, state, port):
    payload = {**{key: supervisor.metadata()[key] for key in ("generation", "process_id")}, "operation_id": uuid4().hex}
    for request_type in ("admin_runtime_reload", "admin_runtime_reload_status"):
        data = payload if request_type == "admin_runtime_reload" else {"operation_id": payload["operation_id"]}
        async with aiohttp.ClientSession() as client, client.ws_connect(f"http://127.0.0.1:{port}/stream") as websocket:
            await websocket.send_json({"request_type": request_type, "request_id": uuid4().hex, "data": data})
            response = await websocket.receive_json(timeout=5)
            assert response["error_code"] == "unauthorized"
    await ad.auth.create_user("observer", "Observer", password="isolated observer long password")
    _, observer_session = await ad.auth.login("observer", "isolated observer long password")
    for request_type in ("admin_runtime_reload", "admin_runtime_reload_status"):
        data = payload if request_type == "admin_runtime_reload" else {"operation_id": payload["operation_id"]}
        response = await management_request({"session": observer_session}, port, request_type, data)
        assert response["error_code"] == "forbidden"
    actor, session = await ad.auth.login("fixture", "isolated fixture long password")
    client, websocket = await hold_websocket({"session": session}, port, administrator=True)
    handler = next(handler for handler in ad.http.stream.handlers.values() if handler._session_id == actor.credential_id)
    original_response = handler._response_success

    async def revoked_after_acceptance(message, data=None):
        if message["request_type"] == "admin_runtime_reload":
            assert await ad.auth.revoke_session_credential(session)
        await original_response(message, data)

    handler._response_success = revoked_after_acceptance
    try:
        await websocket.send_json({"request_type": "admin_runtime_reload", "request_id": uuid4().hex, "data": payload})
        message = await websocket.receive(timeout=5)
        assert message.type == aiohttp.WSMsgType.CLOSE and message.data == 1008
        operation = supervisor._operation
        assert operation.id == payload["operation_id"]
        assert (await supervisor.wait(operation)).status == "rejected"
        assert supervisor.active is ad and not ad.stopping
        response = await management_request(state, port, "admin_runtime_reload_status", {"operation_id": operation.id})
        assert response["data"]["operation"]["status"] == "rejected"
    finally:
        await client.close()
    other = await ad.auth.create_user("other-admin", "Other administrator", password="isolated other administrator password")
    await ad.auth.add_user_to_group(other.id, (await ad.auth.get_group("Administrators"))["id"])
    _, other_session = await ad.auth.login("other-admin", "isolated other administrator password")
    hidden = await management_request({"session": other_session}, port, "admin_runtime_reload_status", {"operation_id": operation.id})
    assert hidden["response_success"] and hidden["data"]["available"] is False
    assert hidden["data"]["outcome"] == "unknown" and "operation" not in hidden["data"]
    conflict = await management_request({"session": other_session}, port, "admin_runtime_reload", payload)
    assert conflict["error_code"] == "operation_conflict"
    idle_timeout = ad.auth._session_idle_timeout
    ad.auth._session_idle_timeout = 2
    try:
        _, expires = await ad.auth.login("fixture", "isolated fixture long password")
        client, websocket = await hold_websocket({"session": expires}, port, administrator=True)
        try:
            message = await websocket.receive(timeout=5)
            assert message.type == aiohttp.WSMsgType.CLOSE and message.data == 1008
            assert supervisor._operation is operation and not ad.stopping
        finally:
            await client.close()
    finally:
        ad.auth._session_idle_timeout = idle_timeout
    return {
        "unauthenticated_rejections": 2, "nonadministrator_rejections": 2,
        "revoked_session_close_code": 1008, "revoked_accepted_operation": "rejected",
        "expired_session_close_code": 1008, "other_administrator_record_isolated": True,
    }


async def exercise_concurrent_management(supervisor, ad, state, port):
    entered, release = asyncio.Event(), asyncio.Event()
    original = supervisor._authorized_reload

    async def delayed(operation, before_execute):
        entered.set()
        await release.wait()
        await original(operation, before_execute)

    supervisor._authorized_reload = delayed
    operation = await submit_runtime_reload(supervisor, ad, state, port, True)
    await entered.wait()
    payload = state["api_connection"][2]
    response = await management_request(state, port, "admin_runtime_reload", {**payload, "operation_id": uuid4().hex})
    assert response["error_code"] == "conflict"
    duplicate = await management_request(state, port, "admin_runtime_reload", payload)
    assert duplicate["response_success"] and duplicate["data"]["operation_id"] == operation.id
    stale = await management_request(state, port, "admin_runtime_reload", {**payload, "operation_id": uuid4().hex, "process_id": uuid4().hex})
    assert stale["error_code"] == "stale_runtime"
    altered = await management_request(state, port, "admin_runtime_reload", {**payload, "generation": uuid4().hex})
    assert altered["error_code"] == "operation_conflict"
    assert supervisor.active is ad and not ad.stopping and len(supervisor.operations) == 1
    release.set()
    await supervisor.wait(operation)
    return operation


async def exercise_lost_acknowledgement(supervisor, ad, state, port, *, timeout=False):
    client, websocket = await hold_websocket(state, port, administrator=True)
    actor = await ad.auth.validate_session(state["session"])
    handler = next(handler for handler in ad.http.stream.handlers.values() if handler._session_id == actor.credential_id)
    original_response = handler._response_success

    async def lose_ack(message, data=None):
        if message["request_type"] == "admin_runtime_reload":
            if timeout:
                await asyncio.Event().wait()
            else:
                await handler.stream.ws.close(code=1001)
        else:
            await original_response(message, data)

    handler._response_success = lose_ack
    payload = {key: state["hello"]["runtime"][key] for key in ("generation", "process_id")}
    payload["operation_id"] = uuid4().hex
    try:
        await websocket.send_json({"request_type": "admin_runtime_reload", "request_id": uuid4().hex, "data": payload})
        message = await websocket.receive(timeout=5)
        assert message.type == aiohttp.WSMsgType.CLOSE and message.data == 1001
        operation = supervisor._operation
        assert operation.id == payload["operation_id"]
        await supervisor.wait(operation)
        assert operation.status == "succeeded"
        response = await management_request(state, port, "admin_runtime_reload_status", {"operation_id": payload["operation_id"]})
        assert response["data"]["operation"]["status"] == "succeeded"
        return operation
    finally:
        await client.close()


async def hold_transaction(ad, entered, release):
    try:
        async with ad.storage.begin() as session:
            await session.execute(text("CREATE TABLE reload_probe (value TEXT)"))
            await session.execute(text("INSERT INTO reload_probe VALUES ('late')"))
            entered.set()
            await release.wait()
            raise RuntimeError("fixture-directed rollback")
    except RuntimeError as error:
        assert str(error) == "fixture-directed rollback"


async def hold_extension_work(entered, release):
    entered.set()
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue


async def exercise(ad, state, port, previous):
    async with asyncio.timeout(10):
        while not ad.utility.startup_complete:
            if ad.utility.loop_task.done():
                ad.utility.loop_task.result()
                raise RuntimeError("Utility exited without readiness")
            await asyncio.sleep(0.01)
        while any(ad.app_management.get_app(name).timers != 1 for name in ("root", "child")):
            await asyncio.sleep(0.01)
    root = ad.app_management.get_app("root")
    plugin = ad.plugins.plugin_objs["fixture_plugin"]["object"]
    assert ad.extensions.records["rel13b-fixture"].status == "active", ad.extensions.records["rel13b-fixture"].error
    if "session" not in state:
        actor, state["session"] = await ad.auth.login("fixture", "isolated fixture long password")
        await ad.auth.set_user_preferences(actor, "admin", {"theme": "fixture-theme"})
        _, state["token"] = await ad.auth.create_access_token(actor.user_id, "fixture")
        await ad.state.add_entity("persistent", "sensor.saved", state="retained")
        theme = ad.storage.storage_dir / "extensions/shared/themes/fixture-theme/theme.json"
        theme.parent.mkdir(parents=True)
        theme.write_text('{"id": "fixture-theme", "specVersion": 1}')
    actor = await ad.auth.validate_session(state["session"])
    assert actor is not None
    assert (await ad.auth.get_user_preferences(actor, "admin"))["theme"] == "fixture-theme"
    assert json.loads((ad.storage.storage_dir / "extensions/shared/themes/fixture-theme/theme.json").read_text()) == {"id": "fixture-theme", "specVersion": 1}
    assert await ad.state.get_state("_test", "persistent", "sensor.saved") == "retained"
    await ad.events.process_event("default", {"event_type": "rel13b_probe", "data": {}})
    async with asyncio.timeout(5):
        while root.calls != 1:
            await asyncio.sleep(0.01)
    if previous is not None:
        old_app, old_plugin = previous
        calls = old_app.calls
        try:
            await old_app.listen_event(old_app.callback, "late_probe")
        except RuntimeError as error:
            assert isinstance(error, RuntimeShutdownError) or "is no longer active" in str(error)
            state["stale_app_rejections"] = state.get("stale_app_rejections", 0) + 1
        else:
            raise AssertionError("Retired application admitted a new event registration")
        before = ad.state.state["fixture_plugin"]["sensor.fixture"]["state"]
        await old_plugin.notify_plugin_started({}, {})
        assert ad.state.state["fixture_plugin"]["sensor.fixture"]["state"] == before
        assert old_app.calls == calls
        assert old_app is not root and old_plugin is not plugin
    base = f"http://127.0.0.1:{port}"
    async with aiohttp.ClientSession() as client:
        async with client.get(base + "/readyz") as response:
            assert response.status == 200
        async with client.get(
            base + "/extensions/rel13b-fixture/status",
            headers={"Cookie": "ad_session=" + state["session"], "Origin": base},
        ) as response:
            assert response.status == 200
        async with client.ws_connect(base + "/stream") as websocket:
            await websocket.send_json(
                {
                    "request_type": "hello",
                    "request_id": "hello",
                    "data": {"client_name": "reload-proof", "token": state["token"]},
                }
            )
            assert (await websocket.receive_json(timeout=5))["response_success"]
    return root, plugin


def fd_targets():
    targets = {}
    for descriptor in Path("/proc/self/fd").iterdir():
        try:
            targets[descriptor.name] = os.readlink(descriptor)
        except FileNotFoundError:
            continue
    return targets


def run(mode, directory, output, *, admin_package=None):
    if mode.startswith("supervisor-"):
        return run_supervisor(mode, directory, output, admin_package=admin_package)
    assert Path(appdaemon.__file__).resolve().parent == ROOT / "appdaemon"
    entry_point, port = prepare(directory)
    result = {"mode": mode, "pid": os.getpid(), "port": port, "cycles": []}

    def publish(stage):
        result["stage"] = stage
        output.write_text(json.dumps(result, indent=2))
        print(stage, flush=True)

    faulthandler.dump_traceback_later(8)
    process = ADMain(cli_args(directory))
    with process, patch("appdaemon.extensions.importlib.metadata.entry_points", return_value=[entry_point]):
        process_callbacks_at_start = len(process._cleanup_stack._exit_callbacks)
        process_logging = process.logging
        process_log_handlers = tuple(process.logging.get_logger().handlers)
        loop = process.loop
        loop.run_until_complete(provision(directory))
        loop.run_until_complete(asyncio.to_thread(lambda: None))
        # The process-cached parser lazily loads ctypes, which retains an executable FD on Python 3.14.
        str_to_dt("2026-01-01T00:00:00Z")
        baseline_threads = set(threading.enumerate())
        baseline_tasks = asyncio.all_tasks(loop)
        baseline_fds = len(list(Path("/proc/self/fd").iterdir()))
        baseline_fd_targets = fd_targets()
        state, previous = {}, None
        runtime_instances = []
        sentinel = loop.create_task(asyncio.Event().wait(), name="process sentinel")
        baseline_tasks.add(sentinel)
        if mode in {"partial-construction", "partial-initialization"}:
            runtime = ADMain(cli_args(directory))
            runtime.loop = loop
            target = "appdaemon.appdaemon.ExtensionManager" if mode == "partial-construction" else "appdaemon.storage.Storage.initialize"
            with patch(target, side_effect=StorageError("controlled partial startup failure")):
                try:
                    with runtime._cleanup_stack, runtime.run_context(loop):
                        raise AssertionError("The partial startup fixture unexpectedly initialized")
                except (StorageError, RuntimeShutdownError):
                    ad = runtime.AD
                    result["shutdown_status"] = ad.shutdown_result.status
                    result["failures"] = list(ad.shutdown_result.failures)
                    result["pending_runtime_tasks"] = len([task for task in ad._runtime_tasks if not task.done()])
                    result["runtime_threads"] = len(ad.executor.live_threads)
                    result["database_ownership"] = ad._database_ownership._file is not None
                    result["retained_handlers"] = len(handlers(ad))
                    assert not result["pending_runtime_tasks"] and not result["runtime_threads"]
                    result["process_sentinel_survived"] = not sentinel.done()
                    sentinel.cancel()
                    loop.run_until_complete(asyncio.gather(sentinel, return_exceptions=True))
                    publish("partial_startup_retired")
                    return
        for cycle in range(4 if mode == "controlled" else 1):
            paths = list(sys.path)
            MainConfig.from_config_file(directory / "appdaemon.yaml")
            runtime = process if mode == "baseline" else ADMain(cli_args(directory))
            process_callbacks = len(runtime._cleanup_stack._exit_callbacks)
            runtime.loop = loop
            with (runtime._cleanup_stack if runtime is not process else nullcontext()), runtime.run_context(loop):
                ad = runtime.AD
                assert all(ad is not retired for retired in runtime_instances)
                runtime_instances.append(ad)
                process.AD = ad
                ad.start()
                previous = loop.run_until_complete(exercise(ad, state, port, previous))
                extension_context = ad.extensions.active_contexts["rel13b-fixture"]
                row = {
                    "cycle": cycle,
                    "pid": os.getpid(),
                    "runtime_id": id(ad),
                    "generation": ad.app_management.objects["root"].id,
                    "plugin_generation": previous[1].generation,
                    "active": snapshot(ad, baseline_tasks, baseline_threads),
                }
                result["cycles"].append(row)
                publish("runtime_ready")
                transaction = None
                if mode == "open-storage":
                    entered, release = asyncio.Event(), asyncio.Event()

                    transaction = loop.create_task(hold_transaction(ad, entered, release), name="external storage lease holder")
                    baseline_tasks.add(transaction)
                    loop.run_until_complete(entered.wait())
                if mode == "busy-worker":
                    gate = threading.Event()
                    ad.executor.submit(gate.wait)
                if mode == "busy-extension":
                    entered, release = asyncio.Event(), asyncio.Event()
                    held_extension_task = extension_context.create_task(hold_extension_work(entered, release), name="cancellation-resistant extension fixture")
                    loop.run_until_complete(entered.wait())
                if mode == "open-websocket":
                    held_client, held_websocket = loop.run_until_complete(hold_websocket(state, port))
                    assert not held_client.closed and not held_websocket.closed
                    result["authenticated_websocket_open"] = True
                if mode == "late-lifecycle":
                    loop.run_until_complete(ad.app_management.stop_app("child"))
                    assert not ad.app_management.objects["child"].running
                    extension_context.config["rel13b_start_during_stop"] = True
                if mode == "invalid-config":
                    config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
                    config["appdaemon"]["latitude"] = "invalid"
                    (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
                    try:
                        MainConfig.from_config_file(directory / "appdaemon.yaml")
                    except ValidationError:
                        result["preflight"] = "rejected_before_shutdown"
                    else:
                        raise AssertionError("Invalid configuration was accepted")
                    assert ad.utility.startup_complete and not ad.stopping
                publish("runtime_stop_started")
                started = time.monotonic()
                if mode == "ownership-failure":
                    with patch.object(ad._database_ownership, "release", side_effect=RuntimeError("controlled ownership release failure")):
                        retirement = loop.run_until_complete(ad.stop())
                else:
                    retirement = loop.run_until_complete(ad.stop())
                row["shutdown_status"] = retirement.status
                row["outstanding"] = list(retirement.outstanding)
                row["failures"] = list(retirement.failures)
                row["stop_seconds"] = time.monotonic() - started
                if mode == "open-websocket":
                    message = loop.run_until_complete(held_websocket.receive(timeout=5))
                    assert message.type == aiohttp.WSMsgType.CLOSE
                    result["websocket_close_code"] = message.data
                    assert held_websocket.closed
                    loop.run_until_complete(held_client.close())
                row["after_stop"] = snapshot(ad, baseline_tasks, baseline_threads)
                row["retained_exit_callbacks"] = len(runtime._cleanup_stack._exit_callbacks)
                assert row["retained_exit_callbacks"] == process_callbacks
                row["retained_runtime_callbacks"] = len(ad.exit_stack._exit_callbacks)
                row["new_import_paths"] = len(sys.path) - len(paths)
                if mode == "ownership-failure":
                    assert not retirement.safe
                    result["retained_logging_guard"] = ad.logging.AD is ad
                    result["outcome"] = "unsafe_shutdown"
                    result["process_sentinel_survived"] = not sentinel.done()
                    sentinel.cancel()
                    loop.run_until_complete(asyncio.gather(sentinel, return_exceptions=True))
                    publish("unsafe_shutdown")
                    return
                if mode == "open-storage":
                    assert not retirement.safe
                    assert ad.storage._closing and ad._database_ownership._file is not None
                    try:
                        loop.run_until_complete(ad.storage.session().__aenter__())
                    except StorageShutdownError:
                        result["new_storage_session_rejected"] = True
                    else:
                        raise AssertionError("Storage admitted a new session while retiring")
                    release.set()
                    loop.run_until_complete(transaction)
                    result["outcome"] = "unsafe_shutdown"
                    result["process_sentinel_survived"] = not sentinel.done()
                    sentinel.cancel()
                    loop.run_until_complete(asyncio.gather(sentinel, return_exceptions=True))
                    publish("unsafe_shutdown")
                    return
                if mode == "closed-extension":
                    assert extension_context._closed
                    try:
                        extension_context.create_task(asyncio.Event().wait(), name="late retired extension task")
                    except RuntimeError:
                        result["closed_context_rejected_task"] = True
                    else:
                        raise AssertionError("Closed extension context admitted new work")
                if mode in {"busy-worker", "busy-extension"}:
                    assert not retirement.safe
                    assert ad._database_ownership._file is not None
                    assert ad.storage._closing
                    ad.state.state["persistent"]["unsafe_probe"] = "retiring namespace ownership retained"
                    result["persistent_namespace_retained"] = True
                    if mode == "busy-worker":
                        gate.set()
                    else:
                        release.set()
                        loop.run_until_complete(held_extension_task)
                    result["outcome"] = "unsafe_shutdown"
                    result["process_sentinel_survived"] = not sentinel.done()
                    sentinel.cancel()
                    loop.run_until_complete(asyncio.gather(sentinel, return_exceptions=True))
                    publish("unsafe_shutdown")
                    return
                assert retirement.safe, retirement
                if mode == "controlled":
                    live = row["after_stop"]
                    assert not any(
                        live[key]
                        for key in (
                            "tasks",
                            "threads",
                            "listener",
                            "storage_engine",
                            "database_ownership",
                            "extension_instances",
                            "app_callbacks",
                            "app_generations_running",
                        )
                    ), live
            row["barrier"] = snapshot(ad, baseline_tasks, baseline_threads)
            row["baseline_fds"] = baseline_fds
            row["baseline_fd_targets"] = baseline_fd_targets
            row["barrier_fd_targets"] = fd_targets()
            if mode == "controlled":
                assert row["barrier"]["handlers"] == 0
                assert row["barrier"]["fds"] == baseline_fds, row
                assert sys.path == paths
                assert not runtime._cleanup_stack._exit_callbacks
                assert len(process._cleanup_stack._exit_callbacks) == process_callbacks_at_start
                assert runtime.logging is process_logging
                assert tuple(process.logging.get_logger().handlers) == process_log_handlers
            else:
                result["outcome"] = "safe_shutdown" if mode != "invalid-config" else "preflight_rejected"
                break
            assert os.getpid() == result["pid"]
        if sentinel is not None:
            result["process_sentinel_survived"] = not sentinel.done()
            sentinel.cancel()
            loop.run_until_complete(asyncio.gather(sentinel, return_exceptions=True))
        process.AD = None
        result["trace"] = (directory / "trace.log").read_text().splitlines()
        result["persistent_extension_counter"] = int((directory / ".storage/extensions/rel13b-fixture/counter").read_text())
        result["stale_app_rejections"] = state.get("stale_app_rejections", 0)
        if mode == "controlled":
            result["outcome"] = "controlled_feasibility_pass"
        publish("completed")
        loop.run_until_complete(loop.shutdown_default_executor())
    assert not process._cleanup_stack._exit_callbacks
    result["process_callbacks_after_teardown"] = len(process._cleanup_stack._exit_callbacks)
    output.write_text(json.dumps(result, indent=2))
    faulthandler.cancel_dump_traceback_later()


def run_supervisor(mode, directory, output, *, admin_package=None):
    original_mode = mode
    api = mode.startswith("supervisor-api-")
    if api:
        mode = mode.replace("supervisor-api-", "supervisor-", 1)
    secret_inheritance = mode == "supervisor-secret-cycles"
    hass_dispatch = mode == "supervisor-hass-cycles"
    if secret_inheritance:
        mode = "supervisor-cycles"
    if hass_dispatch:
        mode = "supervisor-cycles"
    entry_point, port = prepare(directory, secret_inheritance=secret_inheritance, hass_dispatch=hass_dispatch)
    hass_fixture = None
    if hass_dispatch:
        config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
        hass_port = int(config["appdaemon"]["plugins"]["fixture"]["ha_url"].rsplit(":", 1)[1])
        hass_fixture = HomeAssistantFixture(directory, hass_port)
    entry_points = [entry_point]
    browser = mode == "supervisor-browser"
    if browser:
        assert admin_package is not None and (admin_package / "manifest.toml").is_file() and (admin_package / "dist/index.html").is_file()
        packages = directory / "fixture_packages"
        (packages / "appdaemon_admin_extension").symlink_to(admin_package, target_is_directory=True)
        distribution = packages / "rel13b_browser_admin-0.1.dist-info"
        distribution.mkdir()
        (distribution / "METADATA").write_text("Metadata-Version: 2.1\nName: rel13b-browser-admin-fixture\nVersion: 0.1\n")
        (distribution / "entry_points.txt").write_text("[appdaemon.extensions]\nadmin = appdaemon_admin_extension:extension\n")
        (distribution / "RECORD").write_text("appdaemon_admin_extension/__init__.py,,\nappdaemon_admin_extension/manifest.toml,,\n")
        entry_points.extend(importlib.metadata.PathDistribution(distribution).entry_points)
        config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
        config["extensions"]["admin"] = {"enabled": True}
        (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
    process = ADMain(cli_args(directory))
    result = {"mode": original_mode, "pid": os.getpid(), "port": port, "cycles": [], "operations": []}
    baseline_method = None
    if mode == "supervisor-termination-baseline":
        import appdaemon.app_management as management

        source = subprocess.check_output(["git", "show", "689d136fa9e76f51587ae9c57629a33f8d14c3b6:appdaemon/app_management.py"], cwd=ROOT, text=True)
        tree = ast.parse(source)
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AppManagement")
        method = next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_terminate_app_transition")
        namespace = {}
        # Execute only the unchanged repository method to compare the pre-existing behavior.
        exec(compile(ast.Module(body=[method], type_ignores=[]), "<unchanged-base-termination>", "exec"), management.__dict__, namespace)  # noqa: S102
        baseline_method = namespace["_terminate_app_transition"]

    def publish():
        output.write_text(json.dumps(result, indent=2))

    async def controller():
        supervisor = process.supervisor
        baseline_tasks = set(asyncio.all_tasks())
        baseline_threads = set(threading.enumerate())
        state, previous, instances = {}, None, []
        async with asyncio.timeout(330 if browser else 45):
            if mode == "supervisor-stop-initialization":
                entered = asyncio.Event()
                original = supervisor.initialize

                async def initializing(model):
                    ad = await original(model)
                    entered.set()
                    await asyncio.Event().wait()
                    return ad

                supervisor.initialize = initializing
                assert supervisor.request_reload().status == "conflict"
                await entered.wait()
                os.kill(os.getpid(), signal.SIGTERM)
                assert (await supervisor.stop()).safe
                result["outcome"] = "interrupted_initialization"
                result["runtime_started"] = supervisor.active.utility.startup_complete
                publish()
                return
            while supervisor.state in {"created", "initializing"}:
                await asyncio.sleep(0.01)
            assert supervisor.state == "running"
            if browser:
                initial = supervisor.active
                await exercise(initial, state, port, None)
                result["base_url"] = f"http://127.0.0.1:{port}"
                result["outcome"] = "browser_fixture_ready"
                assert initial.extensions.records["admin"].status == "active", initial.extensions.records["admin"].error
                started = time.monotonic()
                observed = set()
                while not supervisor._termination.is_set() and time.monotonic() - started < 300:
                    current = supervisor.active
                    if supervisor.state == "running" and current is not None and current.runtime_generation not in observed:
                        await asyncio.sleep(0.5)
                        observed.add(current.runtime_generation)
                        instances.append(current)
                        row = {
                            "runtime_id": id(current), "runtime_generation": current.runtime_generation,
                            "process_id": supervisor.process_id, "pid": os.getpid(),
                            "active": snapshot(current, baseline_tasks, baseline_threads),
                            "retired": [
                                {
                                    "generation": old.runtime_generation,
                                    "tasks": sum(not task.done() for task in old._runtime_tasks),
                                    "threads": len(old.executor.live_threads) + len(old.threading.live_threads),
                                    "handlers": len(handlers(old)),
                                    "callbacks": sum(len(old.callbacks.callbacks.get(name, {})) for name in ("root", "child")),
                                    "listener": old.http.runner is not None or old.http.site is not None,
                                    "ownership": old._database_ownership._file is not None,
                                }
                                for old in instances[:-1]
                            ],
                        }
                        assert all(not any(value for key, value in retired.items() if key != "generation") for retired in row["retired"]), row
                        result["cycles"].append(row)
                    operations = [operation.record().public_data() for operation in supervisor.operations if operation.owner_id is not None]
                    if result.get("operation_records") != operations:
                        result["operation_records"] = operations
                        result["operations"] = [operation["status"] for operation in operations]
                    publish()
                    await asyncio.sleep(0.1)
                assert (await supervisor.stop()).safe
                result["outcome"] = "browser_fixture_stopped"
                result["trace"] = (directory / "trace.log").read_text().splitlines()
                result["persistent_extension_counter"] = int((directory / ".storage/extensions/rel13b-fixture/counter").read_text())
                publish()
                return
            for cycle in range(4 if mode == "supervisor-cycles" else 1):
                ad = supervisor.active
                assert ad is not None and all(ad is not old for old in instances)
                instances.append(ad)
                previous = await exercise(ad, state, port, previous)
                if hass_dispatch:
                    plugin = ad.plugins.get_plugin_object("fixture_plugin")
                    callback = ad.services.services["fixture_plugin"]["light"]["turn_on"]["callback"]
                    assert callback.__self__ is plugin
                    assert callback.__self__.AD is ad and plugin.is_ready and plugin.connect_event.is_set()
                    if cycle:
                        old = instances[-2]
                        old_plugin = old.plugins.get_plugin_object("fixture_plugin")
                        assert old.services.services is not ad.services.services
                        old.services.clear_plugin_services(old_plugin)
                        await old_plugin.stop()
                        await ad.app_management.get_app("root").service_probe("after_retired_cleanup")
                    if cycle == 1:
                        operation = await ad.plugins.submit_plugin_lifecycle("fixture", "restart", generation=plugin.generation)
                        async with asyncio.timeout(10):
                            while operation.status in {"pending", "running"}:
                                await asyncio.sleep(0.01)
                        assert operation.status == "succeeded", operation.diagnostic
                        previous = await exercise(ad, state, port, previous)
                        replacement = ad.plugins.get_plugin_object("fixture_plugin")
                        assert replacement is not plugin and replacement.generation != plugin.generation
                        result["hass_plugin_restart"] = {"status": operation.status, "generation": replacement.generation}
                    async with asyncio.timeout(5):
                        while any(ad.app_management.get_app(name).calls != 1 for name in ("root", "child")):
                            await asyncio.sleep(0.01)
                    for name in ("root", "child"):
                        assert {"initialize", "timer", "callback"} <= {
                            item["phase"] for item in ad.app_management.get_app(name).service_results
                        }
                if secret_inheritance:
                    from appdaemon.stream.app_inspection import configuration

                    for name in ("root", "child"):
                        assert ad.app_management.objects[name].object.args["credential"] == f"synthetic-generation-{cycle}"
                    detail = await configuration(ad, {"app": "root"})
                    assert detail["configuration"]["credential"] == "!secret shared"
                    assert "synthetic-generation-" not in repr(detail)
                row = {
                    "cycle": cycle,
                    "pid": os.getpid(),
                    "runtime_id": id(ad),
                    "generation": ad.app_management.objects["root"].id,
                    "plugin_generation": previous[1].generation,
                    "runtime_generation": ad.runtime_generation,
                    "process_id": supervisor.process_id,
                    "active": snapshot(ad, baseline_tasks, baseline_threads),
                }
                if hass_dispatch:
                    row["hass_service_results"] = [
                        item for name in ("root", "child") for item in ad.app_management.get_app(name).service_results
                    ]
                result["cycles"].append(row)
                if secret_inheritance:
                    row["secret_generation_verified"] = True
                publish()
                if mode == "supervisor-stop-loop":
                    result["outcome"] = "external_loop_stop"
                    process.loop.stop()
                    return
                if mode == "supervisor-security":
                    result["security"] = await exercise_management_security(supervisor, ad, state, port)
                if mode == "supervisor-concurrent":
                    operation = await exercise_concurrent_management(supervisor, ad, state, port)
                    await reconcile_runtime_reload(supervisor, operation, state, port, row)
                    result["operations"].append(operation.status)
                    await exercise(supervisor.active, state, port, previous)
                if mode in {"supervisor-ack-loss", "supervisor-ack-timeout"}:
                    operation = await exercise_lost_acknowledgement(supervisor, ad, state, port, timeout=mode == "supervisor-ack-timeout")
                    result["operations"].append(operation.status)
                    result["lost_ack_reconciled"] = True
                    await exercise(supervisor.active, state, port, previous)
                if mode == "supervisor-termination-baseline":
                    baseline_patch = patch.object(type(ad.app_management), "_terminate_app_transition", baseline_method)
                    baseline_patch.start()
                if mode in {"supervisor-termination", "supervisor-termination-baseline"}:
                    child = ad.app_management.objects["child"]
                    result["retained_child_generation"] = child.id
                    assert await ad.app_management.stop_app("child")
                    assert ad.app_management.objects["child"] is child
                    assert not ad.app_management.objects["child"].running
                if mode == "supervisor-invalid":
                    config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
                    config["appdaemon"]["latitude"] = "invalid"
                    (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
                    operation = await supervisor.wait(await submit_runtime_reload(supervisor, ad, state, port, api))
                    if api:
                        await reconcile_runtime_reload(supervisor, operation, state, port, row)
                    assert operation.status == "rejected" and supervisor.active is ad and not ad.stopping
                    result["operations"].append(operation.status)
                    row["original_remained_operational"] = True
                if mode.startswith("supervisor-unsafe"):
                    if mode == "supervisor-unsafe-worker":
                        gate = threading.Event()
                        ad.executor.submit(gate.wait)
                    elif mode == "supervisor-unsafe-storage":
                        entered, release = asyncio.Event(), asyncio.Event()
                        storage_tasks = []
                        if api:
                            original_stop = ad.stop

                            async def stop_with_storage(original_stop=original_stop, entered=entered, release=release, storage_tasks=storage_tasks, ad=ad):
                                if not entered.is_set():
                                    storage_tasks.append(asyncio.create_task(hold_transaction(ad, entered, release)))
                                    await entered.wait()
                                return await original_stop()

                            ad.stop = stop_with_storage
                        else:
                            held = asyncio.create_task(hold_transaction(ad, entered, release))
                            await entered.wait()
                    elif mode == "supervisor-unsafe-extension":
                        entered, release = asyncio.Event(), asyncio.Event()
                        held = ad.extensions.active_contexts["rel13b-fixture"].create_task(hold_extension_work(entered, release))
                        await entered.wait()
                    operation = await supervisor.wait(await submit_runtime_reload(supervisor, ad, state, port, api))
                    if api:
                        await reconcile_runtime_reload(supervisor, operation, state, port, row)
                    result["operations"].append(operation.status)
                    assert operation.status == "unsafe_shutdown" and supervisor.active is ad
                    assert ad._database_ownership._file is not None
                    row["after_stop"] = snapshot(ad, baseline_tasks, baseline_threads)
                    if mode == "supervisor-unsafe-worker":
                        gate.set()
                    else:
                        release.set()
                        await (storage_tasks[0] if api and mode == "supervisor-unsafe-storage" else held)
                    publish()
                    raise RuntimeShutdownError("controlled unsafe retirement; replacement is prohibited")
                if mode in {"supervisor-recovery", "supervisor-unrecoverable", "supervisor-cleanup-unsafe", "supervisor-stop-recovery"}:
                    original = supervisor.initialize
                    constructions = []
                    gate = threading.Event()

                    async def failing(model, original=original, constructions=constructions, gate=gate):
                        fresh = await original(model)
                        constructions.append(id(fresh))
                        if mode not in {"supervisor-recovery", "supervisor-stop-recovery"} or model.appdaemon.utility_delay.total_seconds() == 0.123:
                            if mode == "supervisor-cleanup-unsafe":
                                fresh.executor.submit(gate.wait)
                            raise RuntimeError("controlled replacement failure")
                        if mode == "supervisor-stop-recovery":
                            os.kill(os.getpid(), signal.SIGTERM)
                            await asyncio.sleep(0.01)
                        return fresh

                    supervisor.initialize = failing
                    config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
                    config["appdaemon"]["utility_delay"] = 0.123
                    (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
                    operation = await supervisor.wait(await submit_runtime_reload(supervisor, ad, state, port, api))
                    if api:
                        await reconcile_runtime_reload(supervisor, operation, state, port, row)
                    result["operations"].append(operation.status)
                    result["replacement_constructions"] = len(constructions)
                    assert (
                        operation.status
                        == {
                            "supervisor-recovery": "recovered",
                            "supervisor-unrecoverable": "initialization_failed",
                            "supervisor-cleanup-unsafe": "cleanup_unsafe",
                            "supervisor-stop-recovery": "cancelled",
                        }[mode]
                    ), operation.diagnostics
                    assert yaml.safe_load((directory / "appdaemon.yaml").read_text())["appdaemon"]["utility_delay"] == 0.123
                    if mode == "supervisor-cleanup-unsafe":
                        gate.set()
                        publish()
                        raise RuntimeShutdownError("controlled replacement cleanup failure; replacement is prohibited")
                    if mode == "supervisor-recovery":
                        assert supervisor.active.config.utility_delay.total_seconds() == 0.05
                        await exercise(supervisor.active, state, port, previous)
                        previous = None
                if mode in {"supervisor-stop-reload", "supervisor-snapshot"}:
                    entered, release = asyncio.Event(), asyncio.Event()
                    original = ad.plugins.stop

                    async def retiring(entered=entered, release=release, original=original):
                        entered.set()
                        await release.wait()
                        await original()

                    ad.plugins.stop = retiring
                    config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
                    config["appdaemon"]["utility_delay"] = 0.123
                    (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
                    operation = await submit_runtime_reload(supervisor, ad, state, port, api)
                    await entered.wait()
                    if mode == "supervisor-stop-reload":
                        os.kill(os.getpid(), signal.SIGTERM)
                        await asyncio.sleep(0)
                    else:
                        config["appdaemon"]["utility_delay"] = 0.234
                        (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
                    release.set()
                    await supervisor.wait(operation)
                    if api:
                        await reconcile_runtime_reload(supervisor, operation, state, port, row)
                    result["operations"].append(operation.status)
                    result["diagnostics"] = list(operation.diagnostics)
                    if mode == "supervisor-stop-reload":
                        assert operation.status == "cancelled" and supervisor.active is ad
                    else:
                        assert operation.status == "succeeded" and operation.diagnostics
                        assert supervisor.active.config.utility_delay.total_seconds() == 0.123
                if mode == "supervisor-cycles" and cycle < 3:
                    client, websocket = await hold_websocket(state, port)
                    config = yaml.safe_load((directory / "appdaemon.yaml").read_text())
                    expected_delay = round(0.06 + cycle * 0.01, 2)
                    config["appdaemon"]["utility_delay"] = expected_delay
                    if secret_inheritance:
                        secrets = directory / "secrets-next.yaml"
                        secrets.write_text(f"shared: synthetic-generation-{cycle + 1}\n")
                        config["secrets"] = str(secrets)
                        old_config = await ad.app_management.read_config_file(directory / "apps/nested/apps.yaml")
                        assert old_config.root["root"].credential == f"synthetic-generation-{cycle}"
                        if cycle == 1:
                            original_stop = ad.plugins.stop

                            async def change_after_preflight(original_stop=original_stop, secrets=secrets):
                                secrets.write_text("shared: synthetic-unvalidated-secret\n")
                                await original_stop()

                            ad.plugins.stop = change_after_preflight
                    (directory / "appdaemon.yaml").write_text(yaml.safe_dump(config))
                    started = time.monotonic()

                    async def owned_request(ad=ad):
                        requested = supervisor.request_reload(expected_runtime=ad)
                        try:
                            await supervisor.wait(requested)
                        except RuntimeShutdownError:
                            return requested
                        raise AssertionError("Runtime-owned reload request self-waited")

                    operation = (
                        await submit_runtime_reload(supervisor, ad, state, port, True)
                        if api else await ad.create_task(owned_request(), name="runtime reload handoff")
                    )
                    assert supervisor.request_reload(expected_runtime=ad) is operation
                    assert await supervisor.wait(operation) is operation
                    assert operation.status == "succeeded", operation.diagnostics
                    if secret_inheritance:
                        from appdaemon.utils.file import read_config_file
                        from appdaemon.utils.file.yaml import yaml_secret_context

                        with yaml_secret_context(ad.config._yaml_secret_context):
                            retired_config = read_config_file(directory / "apps/nested/apps.yaml")
                        assert retired_config["root"]["credential"] == f"synthetic-generation-{cycle}"
                        row["retired_secret_context_isolated"] = True
                        if cycle == 1:
                            assert operation.diagnostics == ("saved sources changed after preflight; using the validated snapshot",)
                            row["validated_secret_snapshot_preserved"] = True
                    if api:
                        await reconcile_runtime_reload(supervisor, operation, state, port, row)
                    result["operations"].append(operation.status)
                    row["reload_seconds"] = time.monotonic() - started
                    assert supervisor.active.config.utility_delay.total_seconds() == expected_delay
                    assert (await supervisor.wait(supervisor.request_reload(expected_runtime=ad))).status == "stale"
                    message = await websocket.receive(timeout=5)
                    assert message.type == aiohttp.WSMsgType.CLOSE and message.data == 1001
                    await client.close()
                    row["websocket_close_code"] = message.data
                    row["retired"] = {
                        "tasks": len([task for task in ad._runtime_tasks if not task.done()]),
                        "threads": len(ad.executor.live_threads) + len(ad.threading.live_threads),
                        "handlers": len(handlers(ad)),
                        "callbacks": sum(len(ad.callbacks.callbacks.get(name, {})) for name in ("root", "child")),
                        "listener": ad.http.runner is not None or ad.http.site is not None,
                        "ownership": ad._database_ownership._file is not None,
                    }
                    assert not any(row["retired"].values()), row
                    publish()
                else:
                    if mode == "supervisor-cycles":
                        os.kill(os.getpid(), signal.SIGTERM)
                    assert (await supervisor.stop()).safe
                    row["after_stop"] = snapshot(ad, baseline_tasks, baseline_threads)
                    assert not any(row["after_stop"][key] for key in ("tasks", "threads", "handlers", "listener", "database_ownership", "app_callbacks"))
                    if mode == "supervisor-termination-baseline":
                        baseline_patch.stop()
            result["trace"] = (directory / "trace.log").read_text().splitlines()
            result["termination_generations"] = (directory / "termination-generations.log").read_text().splitlines()
            result["persistent_extension_counter"] = int((directory / ".storage/extensions/rel13b-fixture/counter").read_text())
            result["stale_app_rejections"] = state.get("stale_app_rejections", 0)
            result["outcome"] = "supervisor_pass"
            publish()

    faulthandler.dump_traceback_later(350 if browser else 55)
    with process, patch("appdaemon.extensions.importlib.metadata.entry_points", return_value=entry_points):
        process.loop.run_until_complete(provision(directory))
        if hass_fixture is not None:
            process.loop.run_until_complete(hass_fixture.start())
        process.loop.run_until_complete(asyncio.to_thread(lambda: None))
        sentinel = process.loop.create_task(asyncio.Event().wait(), name="process sentinel")
        task = process.loop.create_task(controller(), name="supervisor acceptance controller")

        def controller_finished(done):
            if not done.cancelled() and done.exception() is not None:
                result["controller_failure"] = type(done.exception()).__name__
                process.stop()
                if process.supervisor.state in {"unsafe", "stopping"}:
                    process.loop.stop()

        task.add_done_callback(controller_finished)
        try:
            process.run()
            if browser and not task.done():
                task.cancel()
                process.loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
                result["outcome"] = "browser_fixture_stopped"
                result["trace"] = (directory / "trace.log").read_text().splitlines()
                result["persistent_extension_counter"] = int((directory / ".storage/extensions/rel13b-fixture/counter").read_text())
            else:
                task.result()
        finally:
            result["process_sentinel_survived"] = not sentinel.done()
            result["final_supervisor_state"] = process.supervisor.state
            sentinel.cancel()
            process.loop.run_until_complete(asyncio.gather(sentinel, return_exceptions=True))
            process.loop.run_until_complete(process.loop.shutdown_default_executor())
            if hass_fixture is not None:
                process.loop.run_until_complete(hass_fixture.stop())
                result["hass_service_calls"] = hass_fixture.calls
                result["hass_connections"] = hass_fixture.connections
            publish()
    faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode")
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--admin-package", type=Path)
    arguments = parser.parse_args()
    run(arguments.mode, arguments.directory, arguments.output, admin_package=arguments.admin_package)
