import asyncio
import logging
import shutil
import socket
import ssl
import subprocess
from argparse import Namespace
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import pytest
from aiohttp import WSMsgType, web
from appdaemon.__main__ import ADMain
from appdaemon.appdaemon import AppDaemon
from appdaemon.auth import AuthConfigurationError, AuthenticationError, AuthManager
from appdaemon.authorization import ADMINISTRATOR, PUBLIC
from appdaemon.dependency_manager import DependencyManager
from appdaemon.extensions import ExtensionRecord, PendingHTTPRoute
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.models.config.dashboard import DashboardConfig
from appdaemon.models.config.http import HTTPConfig
from appdaemon.models.config.yaml import MainConfig
from appdaemon.storage import DatabaseOwnershipError, Storage
from appdaemon.stream.socketio_handler import SocketIOHandler
from pydantic import SecretStr
from sqlalchemy import event as sqlalchemy_event


async def provision(config_dir: Path) -> None:
    storage = Storage(config_dir)
    auth = AuthManager(storage, runtime_lifecycle=False)
    try:
        await storage.initialize()
        await auth.initialize()
        await auth.bootstrap_administrator("admin", "first long password")
        await auth.create_group("readers", "Readers")
        for capability in ("state.read", "event.listen", "logs.read"):
            await auth.assign_group_capability((await auth.get_group("readers"))["id"], capability)
        await auth.add_user_to_group((await auth.get_user("admin"))["id"], (await auth.get_group("readers"))["id"])
    finally:
        await auth.dispose()
        await storage.dispose()


async def server_base(ad: AppDaemon) -> str:
    http = ad.http
    assert http is not None
    async with asyncio.timeout(10):
        while http.runner is None or not http.runner.addresses:
            await asyncio.sleep(0.01)
    address = http.runner.addresses[0]
    assert isinstance(address, tuple)
    return f"http://127.0.0.1:{address[1]}"


def production_main(tmp_path: Path, logging_obj, loop, *, transport="ws", auth_mode="managed"):
    app_dir = tmp_path / "apps"
    app_dir.mkdir(exist_ok=True)
    model = MainConfig.model_validate(
        {
            "appdaemon": {
                "config_file": tmp_path / "appdaemon.yaml",
                "config_dir": tmp_path,
                "app_dir": app_dir,
                "latitude": 40.7,
                "longitude": -74.0,
                "elevation": 0,
                "time_zone": "America/New_York",
            },
            "auth": {"mode": auth_mode},
            "http": {"url": "http://127.0.0.1:0", "transport": transport},
            "api": {},
        }
    )
    main = object.__new__(ADMain)
    main.args = Namespace(configfile=None)
    main.loop = loop
    main.model = model
    main._configuration_sources = {}
    main.logging = logging_obj
    main.logger = logging.getLogger("test.production")
    main.dep_manager = DependencyManager(python_files=[], config_files=[])
    return main


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize(("old_admin", "enabled"), [(None, False), ({}, True)])
def test_headless_main_honors_legacy_statistics_settings(tmp_path, logging_obj, old_admin, enabled):
    loop = asyncio.new_event_loop()
    try:
        main = production_main(tmp_path, logging_obj, loop)
        main.model.auth = AuthConfig(mode="legacy")
        main.model.http = None
        main.model.api = None
        main.model.admin = {"stats_update": "none"}
        main.model.old_admin = old_admin
        main.model.appdaemon.disable_apps = True
        main.model.appdaemon.admin_delay = timedelta(seconds=0.05)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    async with asyncio.timeout(5):
                        while not ad.utility.startup_complete:
                            await asyncio.sleep(0.01)
                        if enabled:
                            while len(ad.threading.last_callbacks) < 2:
                                await asyncio.sleep(0.01)
                    assert ad.http is None
                    assert (ad.admin_loop.task is not None) is enabled

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_main_ordered_statistics_feed_without_rest(tmp_path, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        main.model.api = None
        main.model.hadashboard = DashboardConfig(config_dir=tmp_path)
        main.model.appdaemon.disable_apps = True
        main.model.appdaemon.admin_delay = timedelta(seconds=0.05)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                assert ad.http is not None
                assert ad.http.api is None and ad.http.admin is None and ad.http.old_admin is None
                ad.start()

                async def check():
                    base = await server_base(ad)
                    async with asyncio.timeout(5):
                        while len(ad.threading.last_callbacks) < 2:
                            await asyncio.sleep(0.01)
                    user = await ad.auth.get_user("admin")
                    _, token = await ad.auth.create_access_token(user["id"], "reader", capabilities={"state.read"})
                    async with aiohttp.ClientSession() as client:
                        async with client.get(f"{base}/api/appdaemon/state", headers={"Authorization": f"Bearer {token}"}) as response:
                            assert response.status == 404
                        async with client.ws_connect(f"{base}/stream") as ws:
                            await ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "test", "token": token}})
                            assert (await ws.receive_json(timeout=5))["response_success"]
                            await ws.send_json({"request_type": "listen_state_feed", "request_id": "feed", "data": {}})
                            snapshot = await ws.receive_json(timeout=5)
                            assert snapshot["response_success"]
                            assert "sensor.callbacks_average_fired" in snapshot["data"]["state"]["admin"]
                            revision = snapshot["data"]["revision"]
                            ad.threading.current_callbacks_fired += 1
                            async with asyncio.timeout(5):
                                while True:
                                    update = await ws.receive_json()
                                    assert update["response_type"] == "state_feed_update"
                                    change = update["data"]
                                    assert change["revision"] == revision + 1
                                    revision = change["revision"]
                                    if change.get("entity_id") == "sensor.callbacks_average_fired" and change["value"]["state"] > 0:
                                        break

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_managed_production_startup_http_stream_and_shutdown(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                assert ad.http is not None

                async def endpoint(_args, _kwargs):
                    return {"ok": True}, 200

                async def extension(_request):
                    return web.Response(text="extension")

                loop.run_until_complete(ad.http.register_endpoint(endpoint, "example", "example_app"))
                ad.extensions._commit_static_and_http_routes(
                    ExtensionRecord(id="test", name="Test", version="1", status="active"),
                    [],
                    [
                        PendingHTTPRoute("GET", "/extensions/test/public", extension, "none", authorization=PUBLIC),
                        PendingHTTPRoute("GET", "/extensions/test/private", extension, "appdaemon", authorization=ADMINISTRATOR),
                    ],
                )
                (tmp_path / "www" / "secret.txt").write_text("private", encoding="utf-8")
                ad.start()

                async def exercise():
                    base = await server_base(ad)
                    http = ad.http
                    engine = ad.storage.engine
                    assert http is not None and engine is not None
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                        assert (await client.get(f"{base}/api/appdaemon/state")).status == 401
                        assert (await client.head(f"{base}/local/secret.txt")).status == 401
                        assert (await client.get(f"{base}/api/appdaemon/example")).status == 401
                        assert (await client.get(f"{base}/extensions/test/public")).status == 200
                        assert (await client.get(f"{base}/extensions/test/private")).status == 401
                        csrf = await (await client.get(f"{base}/api/appdaemon/auth/csrf")).json()
                        headers = {"Origin": base, "X-CSRF-Token": csrf["csrf_token"]}
                        login = await client.post(
                            f"{base}/api/appdaemon/auth/login",
                            headers=headers,
                            json={"username": "admin", "password": "first long password"},
                        )
                        assert login.status == 200
                        assert (await (await client.get(f"{base}/api/appdaemon/auth/me")).json())["is_administrator"]
                        assert (await client.get(f"{base}/api/appdaemon/example")).status == 200
                        assert (await client.get(f"{base}/extensions/test/private")).status == 200
                        assert (await client.get(f"{base}/api/appdaemon/state", headers={"Authorization": "Bearer invalid"})).status == 401
                        access_token, credential = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "read", capabilities={"state.read", "event.listen", "logs.read"})
                        assert (await client.get(f"{base}/api/appdaemon/state", headers={"Authorization": f"Bearer {credential}"})).status == 200
                        assert (await client.get(f"{base}/api/appdaemon/service/", headers={"Authorization": f"Bearer {credential}"})).status == 403
                        assert (await client.get(f"{base}/api/appdaemon/example", headers={"Authorization": f"Bearer {credential}"})).status == 403
                        assert (await client.get(f"{base}/extensions/test/private", headers={"Authorization": f"Bearer {credential}"})).status == 403
                        async with client.ws_connect(f"{base}/stream") as socket:
                            await socket.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "test", "token": credential}})
                            assert (await socket.receive_json(timeout=5))["response_success"]
                            await socket.send_json(
                                {
                                    "request_type": "listen_state",
                                    "request_id": "listen",
                                    "data": {"namespace": "default", "entity_id": "*"},
                                }
                            )
                            assert (await socket.receive_json(timeout=5))["response_success"]
                            for event, namespace in (("probe", "default"), ("__AD_LOG_EVENT", "admin")):
                                await socket.send_json(
                                    {
                                        "request_type": "listen_event",
                                        "request_id": event,
                                        "data": {"namespace": namespace, "event": event},
                                    }
                                )
                                assert (await socket.receive_json(timeout=5))["response_success"]
                            statements = []

                            def count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
                                statements.append(statement)

                            sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", count_sql)
                            try:
                                await http.stream.process_event(
                                    {
                                        "namespace": "default",
                                        "event_type": "state_changed",
                                        "data": {"entity_id": "sensor.example", "new_state": {"state": "on"}},
                                    }
                                )
                                assert (await socket.receive_json(timeout=5))["response_type"] == "state_changed"
                                producer = ad.events.register_external_event("default", "probe")
                                await http.stream.process_event({"namespace": "default", "event_type": "probe", "data": {}}, producer)
                                assert (await socket.receive_json(timeout=5))["response_type"] == "event"
                                await http.stream.process_event({"namespace": "admin", "event_type": "__AD_LOG_EVENT", "data": {}})
                                assert (await socket.receive_json(timeout=5))["response_type"] == "event"
                                assert not statements
                            finally:
                                sqlalchemy_event.remove(engine.sync_engine, "before_cursor_execute", count_sql)
                            with pytest.raises(DatabaseOwnershipError):
                                ad.storage.database_ownership().acquire()
                            await ad.auth.revoke_access_token(access_token.id)
                            assert (await socket.receive(timeout=5)).type == WSMsgType.CLOSE
                        _, listener = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "listener", capabilities={"event.listen"})
                        async with client.ws_connect(f"{base}/stream") as socket:
                            await socket.send_json({"request_type": "hello", "request_id": "wildcard", "data": {"client_name": "listener", "token": listener}})
                            assert (await socket.receive_json(timeout=5))["response_success"]
                            await socket.send_json({"request_type": "listen_event", "request_id": "all", "data": {"namespace": "*", "event": "*"}})
                            assert (await socket.receive_json(timeout=5))["response_success"]
                            await http.stream.process_event({"namespace": "default", "event_type": "state_changed", "data": {"entity_id": "sensor.secret"}})
                            await http.stream.process_event({"namespace": "admin", "event_type": "__AD_LOG_EVENT", "data": {"message": "secret"}})
                            await http.stream.process_event({"namespace": "default", "event_type": "probe", "data": {"message": "allowed"}}, producer)
                            delivered = await socket.receive_json(timeout=5)
                            assert delivered["data"]["event_type"] == "probe"
                            assert delivered["data"]["data"]["message"] == "allowed"
                        await ad.auth.create_user("reader", "Reader")
                        await ad.auth.add_user_to_group((await ad.auth.get_user("reader"))["id"], (await ad.auth.get_group("readers"))["id"])
                        _, updated_token = await ad.auth.create_access_token((await ad.auth.get_user("reader"))["id"], "updated", capabilities={"logs.read"})
                        async with client.ws_connect(f"{base}/stream") as socket:
                            await socket.send_json({"request_type": "hello", "request_id": "updated", "data": {"client_name": "updated", "token": updated_token}})
                            hello = await socket.receive_json(timeout=5)
                            assert hello["response_success"]
                            assert hello["data"]["auth"]["capabilities"] == ["logs.read"]
                            await ad.auth.remove_group_capability((await ad.auth.get_group("readers"))["id"], "logs.read")
                            assert (await socket.receive(timeout=5)).type == WSMsgType.CLOSE
                        assert (await client.post(f"{base}/api/appdaemon/auth/logout", headers=headers)).status == 200
                        login = await client.post(
                            f"{base}/api/appdaemon/auth/login",
                            headers=headers,
                            json={"username": "admin", "password": "first long password"},
                        )
                        assert login.status == 200
                        async with client.ws_connect(f"{base}/stream", headers={"Origin": base}) as socket:
                            await socket.send_json({"request_type": "hello", "request_id": "browser", "data": {"client_name": "browser"}})
                            assert (await socket.receive_json(timeout=5))["response_success"]
                            entered, release = asyncio.Event(), asyncio.Event()
                            dispose = ad.storage.dispose

                            async def wait_before_dispose():
                                entered.set()
                                await release.wait()
                                await dispose()

                            monkeypatch.setattr(ad.storage, "dispose", wait_before_dispose)
                            stopping = asyncio.create_task(ad.stop())
                            try:
                                assert (await socket.receive(timeout=5)).type == WSMsgType.CLOSE
                                await asyncio.wait_for(entered.wait(), 5)
                                with pytest.raises(DatabaseOwnershipError):
                                    ad.storage.database_ownership().acquire()
                            finally:
                                release.set()
                            await asyncio.wait_for(stopping, 10)

                loop.run_until_complete(exercise())
        owner = Storage(tmp_path).database_ownership()
        owner.acquire()
        owner.release()
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("credential_kind", ["session", "token"])
def test_production_idle_credentials_expire(tmp_path, logging_obj, credential_kind):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        main.model.auth.session_idle_timeout = 2
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    base = await server_base(ad)
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                        if credential_kind == "session":
                            csrf = await (await client.get(f"{base}/api/appdaemon/auth/csrf")).json()
                            login = await client.post(
                                f"{base}/api/appdaemon/auth/login",
                                headers={"Origin": base, "X-CSRF-Token": csrf["csrf_token"]},
                                json={"username": "admin", "password": "first long password"},
                            )
                            assert login.status == 200
                            data = {"client_name": "expiry"}
                        else:
                            _, credential = await ad.auth.create_access_token(
                                (await ad.auth.get_user("admin"))["id"],
                                "expiry",
                                capabilities={"state.read"},
                                expires_at=datetime.now(UTC) + timedelta(seconds=2),
                            )
                            data = {"client_name": "expiry", "token": credential}
                        async with client.ws_connect(f"{base}/stream", headers={"Origin": base}) as ws:
                            await ws.send_json({"request_type": "hello", "request_id": "hello", "data": data})
                            assert (await ws.receive_json(timeout=5))["response_success"]
                            assert (await ws.receive(timeout=6)).type == WSMsgType.CLOSE

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_production_queued_response_and_disable_invalidation(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    base = await server_base(ad)
                    await ad.auth.create_user("reader", "Reader")
                    await ad.auth.add_user_to_group((await ad.auth.get_user("reader"))["id"], (await ad.auth.get_group("readers"))["id"])
                    _, token = await ad.auth.create_access_token((await ad.auth.get_user("reader"))["id"], "test", capabilities={"state.read"})
                    async with aiohttp.ClientSession() as client, client.ws_connect(f"{base}/stream") as ws:
                        await ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "reader", "token": token}})
                        assert (await ws.receive_json(timeout=5))["response_success"]
                        assert ad.http is not None
                        handler = next(iter(ad.http.stream.handlers.values()))
                        entered = asyncio.Event()
                        original = handler.stream.sendclient

                        async def observed(*args, **kwargs):
                            entered.set()
                            return await original(*args, **kwargs)

                        monkeypatch.setattr(handler.stream, "sendclient", observed)
                        await handler.stream.lock.acquire()
                        try:
                            await ws.send_json({"request_type": "get_state", "request_id": "queued", "data": {"namespace": "default"}})
                            await asyncio.wait_for(entered.wait(), 5)
                            await asyncio.wait_for(ad.auth.disable_user((await ad.auth.get_user("reader"))["id"]), 5)
                            await asyncio.wait_for(ad.auth.enable_user((await ad.auth.get_user("reader"))["id"]), 5)
                        finally:
                            handler.stream.lock.release()
                        assert handler._invalidated
                        assert (await ws.receive(timeout=5)).type == WSMsgType.CLOSE

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_production_runtime_recovery_closes_affected_connection(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    base = await server_base(ad)
                    token, credential = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "recovery", capabilities={"state.read"})
                    async with aiohttp.ClientSession() as client, client.ws_connect(f"{base}/stream") as ws:
                        await ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "recovery", "token": credential}})
                        assert (await ws.receive_json(timeout=5))["response_success"]
                        entered, wait = asyncio.Event(), asyncio.Event()
                        original = ad.auth._publish_runtime_state
                        calls = 0

                        async def pause_first():
                            nonlocal calls
                            calls += 1
                            if calls == 1:
                                entered.set()
                                await wait.wait()
                            await original()

                        monkeypatch.setattr(ad.auth, "_publish_runtime_state", pause_first)
                        mutation = asyncio.create_task(ad.auth.revoke_access_token(token.id))
                        await asyncio.wait_for(entered.wait(), 5)
                        assert not ad.auth.runtime_available
                        mutation.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await mutation
                        recovery = ad.auth._recovery_task
                        assert recovery is not None
                        await asyncio.wait_for(recovery, 5)
                        assert ad.auth.runtime_available
                        assert (await ws.receive(timeout=5)).type == WSMsgType.CLOSE

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("failure", ["no_admin", "runtime", "migration", "socketio", "sockjs"])
def test_managed_production_startup_failures_release_ownership(tmp_path, monkeypatch, logging_obj, failure):
    loop = asyncio.new_event_loop()
    try:
        if failure != "no_admin":
            loop.run_until_complete(provision(tmp_path))
        if failure == "runtime":

            async def fail_runtime(self):
                raise RuntimeError("runtime unavailable")

            monkeypatch.setattr(AuthManager, "reload_runtime_state", fail_runtime)
        if failure == "migration":

            def fail_migration(self):
                raise RuntimeError("migration unavailable")

            monkeypatch.setattr(Storage, "_run_migrations", fail_migration)
        main = production_main(tmp_path, logging_obj, loop)
        if failure in {"socketio", "sockjs"}:
            main.model.http.transport = failure
        with ExitStack() as stack:
            main._cleanup_stack = stack
            expected = AuthConfigurationError if failure == "no_admin" else (ValueError if failure in {"socketio", "sockjs"} else RuntimeError)
            with pytest.raises(expected), main.run_context(loop):
                pytest.fail("Managed startup should fail")
        owner = Storage(tmp_path).database_ownership()
        owner.acquire()
        owner.release()
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("disable_apps", [False, True])
def test_managed_production_starts_without_http(tmp_path, monkeypatch, logging_obj, disable_apps):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        main.model.appdaemon.disable_apps = disable_apps
        main.model.http = None
        main.model.api = None
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                assert main.AD.http is None
                assert main.AD.auth.runtime_available
                main.AD.start()
                loop.run_until_complete(main.AD.stop())
        owner = Storage(tmp_path).database_ownership()
        owner.acquire()
        owner.release()
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_managed_server_bind_failure_stops_and_releases_storage(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with socket.socket() as occupied, ExitStack() as stack:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            main.model.http = HTTPConfig.model_validate({"url": f"http://127.0.0.1:{occupied.getsockname()[1]}"})
            main._cleanup_stack = stack
            timeout = loop.call_later(15, loop.stop)
            try:
                with pytest.raises(RuntimeError, match="Managed AppDaemon startup or utility loop failed"):
                    main.run()
            finally:
                timeout.cancel()
        owner = Storage(tmp_path).database_ownership()
        owner.acquire()
        owner.release()
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_managed_production_legacy_compatibility_is_opt_in(tmp_path, monkeypatch, logging_obj):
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

                async def check():
                    base = await server_base(ad)
                    async with aiohttp.ClientSession() as client:
                        legacy = {"x-ad-access": "legacy-secret"}
                        assert (await client.get(f"{base}/api/appdaemon/state", headers=legacy)).status == 200
                        assert (
                            await client.get(
                                f"{base}/api/appdaemon/state",
                                headers={**legacy, "Authorization": "Bearer invalid"},
                            )
                        ).status == 401
                        async with client.ws_connect(f"{base}/stream") as ws:
                            await ws.send_json(
                                {
                                    "request_type": "hello",
                                    "request_id": "legacy",
                                    "data": {"client_name": "legacy", "password": "legacy-secret"},
                                }
                            )
                            assert (await ws.receive_json(timeout=5))["response_success"]

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_managed_production_trusted_proxy_http_and_websocket(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        assert main.model.http is not None
        main.model.http.trusted_proxies = ["127.0.0.1/32"]
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    base = await server_base(ad)
                    forward = {
                        "X-Forwarded-For": "203.0.113.24",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-Host": "appdaemon.example",
                        "X-Forwarded-Port": "443",
                    }
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as client:
                        csrf_response = await client.get(f"{base}/api/appdaemon/auth/csrf", headers=forward)
                        assert csrf_response.status == 200 and csrf_response.cookies["ad_csrf"]["secure"]
                        csrf = (await csrf_response.json())["csrf_token"]
                        headers = {
                            **forward,
                            "Origin": "https://appdaemon.example",
                            "X-CSRF-Token": csrf,
                            "Cookie": f"ad_csrf={csrf}",
                        }
                        denied = await client.post(
                            f"{base}/api/appdaemon/auth/login",
                            headers={**headers, "Origin": "https://attacker.example"},
                            json={"username": "admin", "password": "first long password"},
                        )
                        assert denied.status == 403
                        login = await client.post(
                            f"{base}/api/appdaemon/auth/login",
                            headers=headers,
                            json={"username": "admin", "password": "first long password"},
                        )
                        assert login.status == 200
                        cookie = login.cookies["ad_session"]
                        assert cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Strict"
                        assert ("source", "203.0.113.24") in ad.auth.rate_limiter.attempts
                        headers["Cookie"] += f"; ad_session={cookie.value}"
                        assert (await client.get(f"{base}/api/appdaemon/auth/me", headers=headers)).status == 200
                        async with client.ws_connect(f"{base}/stream", headers={**headers, "Origin": "https://attacker.example"}) as ws:
                            await ws.send_json({"request_type": "hello", "request_id": "bad", "data": {"client_name": "browser"}})
                            assert not (await ws.receive_json(timeout=5))["response_success"]
                        async with client.ws_connect(f"{base}/stream", headers=headers) as ws:
                            await ws.send_json({"request_type": "hello", "request_id": "browser", "data": {"client_name": "browser"}})
                            assert (await ws.receive_json(timeout=5))["response_success"]
                        _, token = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "proxy", capabilities={"state.read"})
                        response = await client.get(f"{base}/api/appdaemon/state", headers={**forward, "Authorization": f"Bearer {token}"})
                        assert response.status == 200
                        async with client.ws_connect(f"{base}/stream", headers=forward) as ws:
                            await ws.send_json({"request_type": "hello", "request_id": "token", "data": {"client_name": "token", "token": token}})
                            assert (await ws.receive_json(timeout=5))["response_success"]
                        logout = await client.post(f"{base}/api/appdaemon/auth/logout", headers=headers)
                        deleted = logout.cookies["ad_session"]
                        assert logout.status == 200 and deleted["max-age"] == "0"
                        assert deleted["secure"] and deleted["httponly"] and deleted["samesite"] == "Strict"
                        assert (await client.get(f"{base}/api/appdaemon/auth/csrf", headers={**forward, "X-Forwarded-Port": "0"})).status == 400
                        assert (await client.get(f"{base}/api/appdaemon/auth/csrf")).status == 400

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL is needed for the isolated HTTPS proxy")
def test_managed_production_https_terminating_proxy(tmp_path, monkeypatch, logging_obj):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost", "-days", "1"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        assert main.model.http is not None
        main.model.http.trusted_proxies = ["127.0.0.1"]
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    base = await server_base(ad)
                    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    tls.load_cert_chain(cert, key)
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as upstream:

                        async def proxy(request):
                            headers = {name: request.headers[name] for name in ("Origin", "Cookie", "X-CSRF-Token", "Content-Type") if name in request.headers}
                            headers.update(
                                {
                                    "X-Forwarded-For": request.remote,
                                    "X-Forwarded-Proto": "https",
                                    "X-Forwarded-Host": "127.0.0.1",
                                    "X-Forwarded-Port": str(port),
                                }
                            )
                            async with upstream.request(request.method, base + request.path_qs, headers=headers, data=await request.read()) as response:
                                return web.Response(
                                    status=response.status,
                                    body=await response.read(),
                                    headers={name: value for name, value in response.headers.items() if name.lower() not in {"content-length", "transfer-encoding"}},
                                )

                        app = web.Application()
                        app.router.add_route("*", "/{path:.*}", proxy)
                        runner = web.AppRunner(app)
                        await runner.setup()
                        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
                        await site.start()
                        port = runner.addresses[0][1]
                        origin = f"https://127.0.0.1:{port}"
                        try:
                            async with aiohttp.ClientSession(
                                connector=aiohttp.TCPConnector(ssl=False),
                                cookie_jar=aiohttp.CookieJar(unsafe=True),
                            ) as browser:
                                csrf_response = await browser.get(origin + "/api/appdaemon/auth/csrf", headers={"X-Forwarded-For": "spoofed"})
                                csrf = (await csrf_response.json())["csrf_token"]
                                assert csrf_response.cookies["ad_csrf"]["secure"]
                                login = await browser.post(
                                    origin + "/api/appdaemon/auth/login",
                                    headers={"Origin": origin, "X-CSRF-Token": csrf, "X-Forwarded-Proto": "http"},
                                    json={"username": "admin", "password": "first long password"},
                                )
                                assert login.status == 200 and login.cookies["ad_session"]["secure"]
                                assert (await browser.get(origin + "/api/appdaemon/auth/me")).status == 200
                                logout = await browser.post(
                                    origin + "/api/appdaemon/auth/logout",
                                    headers={"Origin": origin, "X-CSRF-Token": csrf},
                                )
                                assert logout.status == 200 and logout.cookies["ad_session"]["secure"]
                                assert ("source", "127.0.0.1") in ad.auth.rate_limiter.attempts
                        finally:
                            await runner.cleanup()

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_untrusted_forwarded_addresses_cannot_evade_production_rate_limit(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()
                sources = []

                async def reject_login(username, password, *, source=None):
                    sources.append(source)
                    raise AuthenticationError("Invalid credentials")

                monkeypatch.setattr(ad.auth, "login", reject_login)

                async def check():
                    base = await server_base(ad)
                    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
                        csrf_response = await client.get(
                            f"{base}/api/appdaemon/auth/csrf",
                            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "attacker.example"},
                        )
                        assert not csrf_response.cookies["ad_csrf"]["secure"]
                        csrf = await csrf_response.json()
                        spoofed_origin = await client.post(
                            f"{base}/api/appdaemon/auth/login",
                            headers={"Origin": "https://attacker.example", "X-CSRF-Token": csrf["csrf_token"], "X-Forwarded-Proto": "https", "X-Forwarded-Host": "attacker.example"},
                            json={"username": "admin", "password": "incorrect"},
                        )
                        assert spoofed_origin.status == 403
                        for index in range(31):
                            response = await client.post(
                                f"{base}/api/appdaemon/auth/login",
                                headers={
                                    "Origin": base,
                                    "X-CSRF-Token": csrf["csrf_token"],
                                    "X-Forwarded-For": f"203.0.113.{index + 1}",
                                },
                                json={"username": f"user{index}", "password": "incorrect"},
                            )
                            assert response.status == (401 if index < 30 else 429)
                        assert sources == ["127.0.0.1"] * 30

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
def test_production_managed_connection_limit_and_handshake_timeout(tmp_path, monkeypatch, logging_obj):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(provision(tmp_path))
        main = production_main(tmp_path, logging_obj, loop)
        assert main.model.http is not None
        main.model.http.managed_stream_max_connections = 1
        main.model.http.managed_stream_handshake_timeout = 0.3
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                ad.start()

                async def check():
                    base = await server_base(ad)
                    async with aiohttp.ClientSession() as client:
                        async with client.ws_connect(f"{base}/stream") as first:
                            with pytest.raises(aiohttp.WSServerHandshakeError) as error:
                                await client.ws_connect(f"{base}/stream")
                            assert error.value.status == 503
                            assert (await first.receive(timeout=3)).type == WSMsgType.CLOSE
                        async with client.ws_connect(f"{base}/stream") as second:
                            assert (await second.receive(timeout=3)).type == WSMsgType.CLOSE

                loop.run_until_complete(check())
    finally:
        loop.close()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize(("transport", "path"), [("sockjs", "/stream/info"), ("socketio", "/socket.io/?EIO=4&transport=polling")])
def test_legacy_production_transport_registration(tmp_path, logging_obj, transport, path):
    loop = asyncio.new_event_loop()
    try:
        main = production_main(tmp_path, logging_obj, loop, transport=transport, auth_mode="legacy")
        with ExitStack() as stack:
            main._cleanup_stack = stack
            with main.run_context(loop):
                ad = main.AD
                if transport == "socketio":
                    http = ad.http
                    assert http is not None
                    handler = http.stream.stream_handler
                    assert isinstance(handler, SocketIOHandler)
                    handler.sio.eio.ping_interval = 0
                ad.start()

                async def check():
                    base = await server_base(ad)
                    async with aiohttp.ClientSession() as client:
                        assert (await client.get(f"{base}{path}")).status == 200

                loop.run_until_complete(check())
    finally:
        loop.close()
