import asyncio
import logging
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import wraps
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientTimeout, web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.auth import INITIAL_CAPABILITIES, AuthManager
from appdaemon.authorization import ADMINISTRATOR, PUBLIC, capabilities
from appdaemon.events import Events
from appdaemon.extensions import ExtensionManager, ExtensionRecord, PendingHTTPRoute
from appdaemon.http import HTTP
from appdaemon.http_auth import ManagedHTTPAuth
from appdaemon.log_history import LogHistory
from appdaemon.services import Services
from appdaemon.storage import Storage
from appdaemon.stream.managed import ManagedADStream, ManagedRequestHandler
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.exc import SQLAlchemyError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.ci
@pytest.mark.parametrize(
    ("peer", "name", "expected_peer", "expected_name"),
    [
        ("192.0.2.1", "admin-client", '"192.0.2.1"', '"admin-client"'),
        (None, None, "unknown", "unknown"),
        ("::1", "client\nFORGED\x1b", '"::1"', '"client\\nFORGED\\u001b"'),
        ("192.0.2.2", "ad_at_" + "x" * 43, '"192.0.2.2"', '"[redacted]"'),
    ],
)
async def test_managed_authentication_timeout_log_is_safe(peer, name, expected_peer, expected_name):
    handler = MagicMock()
    handler.authed = False
    handler._peer = peer
    handler._pending_client_name = name
    ManagedRequestHandler._authentication_timeout(handler)
    template, *arguments = handler.logger.info.call_args.args
    message = template % tuple(arguments)
    assert f"peer={expected_peer}" in message
    assert f"client={expected_name}" in message
    assert "\n" not in message and "\x1b" not in message
    handler._invalidate.assert_called_once_with("authentication_timeout")


@pytest.mark.ci
async def test_timeout_identifies_client_during_pending_authentication():
    handler = ManagedRequestHandler.__new__(ManagedRequestHandler)
    handler.authed = False
    handler._peer = "192.0.2.1"
    handler._pending_client_name = None
    handler._upgrade_request = MagicMock(cookies={})
    handler.source = "192.0.2.1"
    handler.logger = MagicMock()
    handler._invalidate = MagicMock()
    handler.AD = MagicMock()
    handler.AD.auth.rate_limiter.admit.return_value = True
    started = asyncio.Event()

    async def pending_validation(token):
        started.set()
        await asyncio.Event().wait()

    handler.AD.auth.validate_access_token = pending_validation
    token = "ad_at_" + "x" * 43
    task = asyncio.create_task(handler.hello({"client_name": "client-name", "token": token}, "request"))
    await started.wait()
    ManagedRequestHandler._authentication_timeout(handler)
    template, *arguments = handler.logger.info.call_args.args
    message = template % tuple(arguments)
    assert 'client="client-name"' in message
    assert token not in message
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@asynccontextmanager
async def server(tmp_path):
    ad = MagicMock()
    audit_logger = logging.getLogger("test-authorization-audit")
    ad.logging.get_audit.return_value = audit_logger
    ad.storage = Storage(tmp_path)
    await ad.storage.initialize()
    ad.auth = AuthManager(ad)
    await ad.auth.initialize()
    ad.sched = None
    ad.apps_enabled = False
    ad.plugins.get_plugin_object.return_value = None
    ad.events = Events(ad)
    ad.services = Services(ad)
    ad.services.services = {}
    ad.services.services_lock = threading.RLock()
    ad.services.app_registered_services = defaultdict(set)
    ad.state.get_entity.return_value = {"sensor.example": {"state": "on"}}
    ad.logging.get_admin_logs = AsyncMock(return_value={"audit": {"lines": ["audit"]}})
    ad.thread_async.call_async_no_wait.side_effect = lambda fn, *args: asyncio.create_task(fn(*args))

    auth_http = ManagedHTTPAuth(ad.auth)

    http = HTTP.__new__(HTTP)
    http.AD = ad
    http.logger = logging.getLogger("test-authorization")
    http.access = http.logger
    http.valid_tokens = []
    http.dashboard_obj = None
    http.app_endpoints = {}
    http.app_routes = {}
    http.app = web.Application(middlewares=[auth_http.middleware])
    ad.http = http
    http.stream = ManagedADStream(ad, http.app, "ws")
    http.app.router.add_get("/api/appdaemon/auth/csrf", auth_http.csrf)
    http.app.router.add_post("/api/appdaemon/auth/login", auth_http.login)
    http.setup_api_routes()
    http.app.router.add_get("/app/{route}", http.app_webserver)

    async def unclassified(request):
        return web.Response(text="private")

    http.app.router.add_get("/unclassified", unclassified)
    manager = ExtensionManager.__new__(ExtensionManager)
    manager.ad = ad
    manager.logger = http.logger
    manager.committed_routes = {}
    record = ExtensionRecord(id="test", name="Test", version="1", status="active")
    ad.extension_callback = AsyncMock(side_effect=lambda request: web.Response(text="ok"))
    manager._commit_static_and_http_routes(
        record,
        [],
        [
            PendingHTTPRoute("GET", "/extensions/test/restricted", ad.extension_callback, "none"),
            PendingHTTPRoute("GET", "/extensions/test/read", ad.extension_callback, "appdaemon", authorization=capabilities("state.read")),
            PendingHTTPRoute("GET", "/extensions/test/public", ad.extension_callback, "none", authorization=PUBLIC),
        ],
    )

    try:
        async with TestClient(TestServer(http.app), timeout=ClientTimeout(total=3)) as client:
            yield ad, http, client
    finally:
        await ad.auth.dispose()
        await ad.storage.dispose()


async def make_token(auth, username, caps):
    await auth.create_user(username, username)
    group = f"{username}-group"
    await auth.create_group(group, group)
    for cap in caps:
        await auth.assign_group_capability((await auth.get_group(group))["id"], cap)
    await auth.add_user_to_group((await auth.get_user(username))["id"], (await auth.get_group(group))["id"])
    _, credential = await auth.create_access_token((await auth.get_user(username))["id"], "test", capabilities=set(caps))
    return credential


async def test_login_recovers_from_invalid_cookie_with_managed_middleware(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        await ad.auth.create_user("user", "User", password="x" * 15)
        client.session.cookie_jar.update_cookies({"ad_session": "invalid"}, response_url=client.make_url("/"))
        csrf = await client.get("/api/appdaemon/auth/csrf")
        token = (await csrf.json())["csrf_token"]
        response = await client.post(
            "/api/appdaemon/auth/login",
            headers={"Origin": str(client.make_url("/")).rstrip("/"), "X-CSRF-Token": token},
            json={"username": "user", "password": "x" * 15},
        )
        assert response.status == 200 and "ad_session" in response.cookies


async def request(socket, kind, data=None):
    await socket.send_json({"request_type": kind, "request_id": "id", "data": data or {}})
    return await socket.receive_json(timeout=5)


def headers(token):
    return {"Authorization": f"Bearer {token}"}


async def test_rest_and_stream_current_permissions_and_no_fallback(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    async with server(tmp_path) as (ad, _, client):
        token = await make_token(ad.auth, "reader", {"state.read"})
        response = await client.get("/api/appdaemon/state", headers=headers(token))
        assert response.status == 200 and (await response.json())["state"]["sensor.example"]["state"] == "on"
        assert (await client.get("/api/appdaemon/logs", headers=headers(token))).status == 403
        assert (await client.get("/api/appdaemon/state", headers=headers("invalid"))).status == 401
        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            assert (await request(socket, "get_state"))["response_success"]
            assert (await request(socket, "listen_state", {"namespace": "default", "entity_id": "*"}))["response_success"]
            handler = next(iter(ad.http.stream.handlers.values()))
            await handler._event({"namespace": "default", "event_type": "state_changed", "data": {"entity_id": "sensor.example", "new_state": "on"}})
            assert (await socket.receive_json(timeout=3))["response_type"] == "state_changed"
            denied = await request(socket, "get_logs")
            assert denied["error_code"] == "forbidden"
            assert not (await request(socket, "listen_event", {"namespace": "*", "event": "*"}))["response_success"]
            await ad.auth.remove_group_capability((await ad.auth.get_group("reader-group"))["id"], "state.read")
            assert (await client.get("/api/appdaemon/state", headers=headers(token))).status == 403
            assert (await socket.receive(timeout=3)).type == web.WSMsgType.CLOSE
        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            assert (await request(socket, "get_state"))["error_code"] == "forbidden"
        assert "auth.authorization.denied" in caplog.text
        assert token not in caplog.text


async def test_administrator_session_and_scoped_administrator_token(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        await ad.auth.bootstrap_administrator("admin", "x" * 15)
        await ad.auth.create_group("full", "Full")
        for capability in INITIAL_CAPABILITIES:
            await ad.auth.assign_group_capability((await ad.auth.get_group("full"))["id"], capability)
        await ad.auth.add_user_to_group((await ad.auth.get_user("admin"))["id"], (await ad.auth.get_group("full"))["id"])
        session, cookie = await ad.auth.login("admin", "x" * 15)
        _, token = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "scoped", capabilities=set(INITIAL_CAPABILITIES))
        response = await client.get("/api/appdaemon/service/", cookies={"ad_session": cookie})
        assert response.status == 200
        response = await client.get("/api/appdaemon/service/", headers=headers(token))
        assert response.status == 403
        callback = AsyncMock(return_value="done")

        async def service_callback(*args, **kwargs):
            return await callback(*args, **kwargs)

        ad.services.register_service("default", "example", "admin", service_callback, silent=True)
        url = "/api/appdaemon/service/default/example/admin"
        assert (await client.post(url, headers=headers(token), json={})).status == 403
        callback.assert_not_awaited()
        client.session.cookie_jar.update_cookies({"ad_session": cookie}, response_url=client.make_url("/"))
        csrf = await client.get("/api/appdaemon/auth/csrf")
        csrf_token = (await csrf.json())["csrf_token"]
        response = await client.post(
            url,
            headers={"Origin": str(client.make_url("/")).rstrip("/"), "X-CSRF-Token": csrf_token},
            json={},
        )
        assert response.status == 200
        callback.assert_awaited_once()
        assert (await client.get("/unclassified", cookies={"ad_session": cookie})).status == 200
        assert (await client.get("/unclassified", headers=headers(token))).status == 403
        client.session.cookie_jar.clear()
        assert (await client.get("/unclassified")).status == 401
        assert session.method == "session"


async def test_nonadministrator_session_and_log_access(tmp_path):
    async with server(tmp_path) as (ad, http, client):
        await ad.auth.create_user("user", "User", password="x" * 15)
        await ad.auth.create_group("logs", "Logs")
        await ad.auth.assign_group_capability((await ad.auth.get_group("logs"))["id"], "logs.read")
        await ad.auth.add_user_to_group((await ad.auth.get_user("user"))["id"], (await ad.auth.get_group("logs"))["id"])
        _, cookie = await ad.auth.login("user", "x" * 15)
        assert (await client.get("/api/appdaemon/state", cookies={"ad_session": cookie})).status == 403
        response = await client.get("/api/appdaemon/logs", cookies={"ad_session": cookie})
        assert response.status == 200 and (await response.json())["logs"]["audit"]["lines"] == ["audit"]
        client.session.cookie_jar.update_cookies({"ad_session": cookie}, response_url=client.make_url("/"))
        async with client.ws_connect("/stream", headers={"Origin": str(client.make_url("/")).rstrip("/")}) as socket:
            assert (await request(socket, "hello", {"client_name": "browser"}))["response_success"]
            assert (await request(socket, "get_logs"))["data"]["audit"]["lines"] == ["audit"]
            assert (await request(socket, "listen_event", {"namespace": "admin", "event": "__AD_LOG_EVENT"}))["response_success"]
            handler = next(iter(http.stream.handlers.values()))
            await handler._event({"namespace": "admin", "event_type": "__AD_LOG_EVENT", "data": {"message": "audit"}})
            assert (await socket.receive_json(timeout=3))["data"]["data"]["message"] == "audit"


async def test_log_source_discovery_requires_logs_read(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        sources = [{"id": "custom_log", "name": "Custom", "canonical_id": "custom_log"}]
        ad.logging.get_log_sources.return_value = sources
        denied = await make_token(ad.auth, "event-reader", {"event.listen"})
        allowed = await make_token(ad.auth, "log-reader", {"logs.read"})
        async with client.ws_connect("/stream") as socket:
            hello = await request(socket, "hello", {"client_name": "client", "token": denied})
            assert "log_sources_v1" in hello["data"]["features"]
            response = await request(socket, "get_log_sources")
            assert not response["response_success"]
            ad.logging.get_log_sources.assert_not_called()
        async with client.ws_connect("/stream") as socket:
            await request(socket, "hello", {"client_name": "client", "token": allowed})
            response = await request(socket, "get_log_sources")
            assert response["response_success"]
            assert response["data"] == sources
            response = await request(socket, "get_log_sources", {"unexpected": True})
            assert not response["response_success"]
            group = await ad.auth.get_group("log-reader-group")
            await ad.auth.remove_group_capability(group["id"], "logs.read")
            await socket.receive(timeout=3)
            assert socket.closed
        async with client.ws_connect("/stream") as socket:
            await request(socket, "hello", {"client_name": "client", "token": allowed})
            response = await request(socket, "get_log_sources")
            assert not response["response_success"]


async def test_log_feed_and_file_history_authorization(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        path = tmp_path / "custom.log"
        path.write_text("first\nsecond\n", encoding="utf-8")
        ad.logging.log_history = LogHistory()
        ad.logging.config = {"custom": {"filename": str(path)}}
        ad.logging.get_log_sources.return_value = [{"id": "custom", "name": "Custom", "canonical_id": "custom"}]
        allowed = await make_token(ad.auth, "feed-reader", {"logs.read"})
        denied = await make_token(ad.auth, "feed-denied", {"event.listen"})
        async with client.ws_connect("/stream") as socket:
            await request(socket, "hello", {"client_name": "client", "token": denied})
            assert not (await request(socket, "listen_log_feed"))["response_success"]
            assert not (await request(socket, "get_log_file", {"source": "custom"}))["response_success"]
        async with client.ws_connect("/stream") as socket:
            await request(socket, "hello", {"client_name": "client", "token": allowed})
            result = await request(socket, "get_log_file", {"source": "custom", "max_bytes": 7})
            assert result["data"]["text"] == "second\n"
            assert result["data"]["truncated"]
            assert not (await request(socket, "get_log_file", {"source": str(path)}))["response_success"]
            result = await request(socket, "listen_log_feed")
            assert result["response_success"]
            ad.logging.log_history.append("custom", logging.LogRecord("custom.logger", logging.INFO, __file__, 1, "hello", (), None))
            update = await socket.receive_json(timeout=3)
            assert update["response_type"] == "log_feed_update"
            assert update["data"]["records"][0]["message"] == "hello"
            group = await ad.auth.get_group("feed-reader-group")
            await ad.auth.remove_group_capability(group["id"], "logs.read")
            await socket.receive(timeout=3)
            assert socket.closed


async def test_live_feed_receives_actual_console_logging(tmp_path, make_logging, capsys):
    logs = make_logging({"main_log": {"filename": "STDOUT"}})
    async with server(tmp_path) as (ad, _, client):
        ad.logging.log_history = logs.log_history
        token = await make_token(ad.auth, "real-log-reader", {"logs.read"})
        async with client.ws_connect("/stream") as socket:
            await request(socket, "hello", {"client_name": "client", "token": token})
            snapshot = await request(socket, "listen_log_feed")
            logs.config["main_log"]["logger"].warning("live first\nlive second")
            event = await socket.receive_json(timeout=3)
            assert event["data"]["sequence"] > snapshot["data"]["sequence"]
            assert event["data"]["records"][-1]["message"] == "live first\nlive second"
            assert "live first\nlive second" in capsys.readouterr().out


async def test_log_file_read_is_invalidated_during_revocation(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        path = tmp_path / "private.log"
        path.write_text("private fixture", encoding="utf-8")
        ad.logging.config = {"custom": {"filename": str(path)}}
        ad.logging.get_log_sources.return_value = [{"id": "custom", "name": "Custom", "canonical_id": "custom"}]
        token = await make_token(ad.auth, "file-reader", {"logs.read"})
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_read(fn):
            started.set()
            await release.wait()
            return fn()

        async with client.ws_connect("/stream") as socket:
            await request(socket, "hello", {"client_name": "client", "token": token})
            with patch("appdaemon.stream.managed.asyncio.to_thread", side_effect=delayed_read):
                await socket.send_json({"request_type": "get_log_file", "request_id": "file", "data": {"source": "custom"}})
                await asyncio.wait_for(started.wait(), 3)
                group = await ad.auth.get_group("file-reader-group")
                await ad.auth.remove_group_capability(group["id"], "logs.read")
                release.set()
                message = await socket.receive(timeout=3)
                assert message.type.name in {"CLOSE", "CLOSED"}
                assert "private fixture" not in str(message.data)


async def test_storage_errors_fail_closed_without_side_effects(tmp_path, caplog):
    async with server(tmp_path) as (ad, _, client):
        token = await make_token(ad.auth, "reader", {"state.read"})
        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            ad.auth.validate_access_token = AsyncMock(side_effect=SQLAlchemyError(f"sensitive {token}"))
            handler = next(iter(ad.http.stream.handlers.values()))
            handler.auth_context = replace(handler.auth_context, current_validator=AsyncMock(side_effect=SQLAlchemyError(f"sensitive {token}")))
            denied = await request(socket, "get_state")
            assert denied["error_code"] == "unavailable"
            assert token not in str(denied)
            ad.state.get_entity.assert_not_called()
            assert (await client.get("/api/appdaemon/state", headers=headers(token))).status == 503
        assert token not in caplog.text


async def test_service_policies_and_shared_side_effect_boundary(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        token = await make_token(ad.auth, "caller", {"service.call", "state.read"})
        called = AsyncMock(return_value="done")
        no_service = await make_token(ad.auth, "no-service", {"state.read"})

        async def service_callback(*args, **kwargs):
            return await called(*args, **kwargs)

        ad.services.register_service("default", "example", "safe", service_callback, silent=True)
        url = "/api/appdaemon/service/default/example/safe"
        assert (await client.post(url, headers=headers(token), json={})).status == 403
        called.assert_not_awaited()
        ad.services.set_external_service_policy("default", "example", "safe", capabilities("state.read"))
        assert (await client.post(url, headers=headers(no_service), json={})).status == 403
        called.assert_not_awaited()
        assert (await client.post(url, headers=headers(token), json={})).status == 200
        assert called.await_count == 1
        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            assert (await request(socket, "call_service", {"namespace": "default", "service": "example/safe"}))["response_success"]
            assert called.await_count == 2
            ad.services.set_external_service_policy("default", "example", "safe", ADMINISTRATOR)
            assert (await request(socket, "call_service", {"namespace": "default", "service": "example/safe"}))["error_code"] == "forbidden"
            assert called.await_count == 2
        await ad.services.call_service("default", "example", "safe", {})
        assert called.await_count == 3


async def test_external_service_namespace_override_requires_administrator(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        await ad.auth.bootstrap_administrator("admin", "x" * 15)
        await ad.auth.create_group("admin-call", "Admin call")
        await ad.auth.assign_group_capability((await ad.auth.get_group("admin-call"))["id"], "service.call")
        await ad.auth.add_user_to_group((await ad.auth.get_user("admin"))["id"], (await ad.auth.get_group("admin-call"))["id"])
        _, scoped_admin = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "scoped", capabilities={"service.call"})
        token = await make_token(ad.auth, "caller", {"service.call"})
        called = AsyncMock(return_value="done")

        async def service_callback(*args, **kwargs):
            return await called(*args, **kwargs)

        ad.services.register_service("default", "example", "safe", service_callback, silent=True)
        ad.services.set_external_service_policy("default", "example", "safe", capabilities("service.call"))
        url = "/api/appdaemon/service/default/example/safe"
        assert (await client.post(url, headers=headers(token), json={"namespace": "other"})).status == 403
        assert (await client.post(url, headers=headers(token), json={"json_args": '{"namespace":"other"}'})).status == 403
        assert (await client.post(url, headers=headers(scoped_admin), json={"namespace": "other"})).status == 403
        called.assert_not_awaited()
        assert (await client.post(url, headers=headers(token), json={"namespace": "default"})).status == 200
        assert called.await_count == 1

        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            payload = {"namespace": "default", "service": "example/safe", "data": {"namespace": "other"}}
            assert (await request(socket, "call_service", payload))["error_code"] == "forbidden"
            assert called.await_count == 1
            payload["data"]["namespace"] = "default"
            assert (await request(socket, "call_service", payload))["response_success"]
            assert called.await_count == 2

        await ad.services.call_service("default", "example", "safe", {"namespace": "other"})
        assert called.await_count == 3
        assert called.await_args.args[0] == "other"

        _, cookie = await ad.auth.login("admin", "x" * 15)
        client.session.cookie_jar.update_cookies({"ad_session": cookie}, response_url=client.make_url("/"))
        csrf = await client.get("/api/appdaemon/auth/csrf")
        response = await client.post(
            url,
            headers={"Origin": str(client.make_url("/")).rstrip("/"), "X-CSRF-Token": (await csrf.json())["csrf_token"]},
            json={"namespace": "other"},
        )
        assert response.status == 200
        assert called.await_count == 4
        assert called.await_args.args[0] == "other"


async def test_negotiated_service_discovery_and_invocation(tmp_path):
    async with server(tmp_path) as (ad, _, client):
        await ad.auth.bootstrap_administrator("admin", "x" * 15)
        caller = await make_token(ad.auth, "caller", {"service.call"})
        reader = await make_token(ad.auth, "reader", {"state.read"})
        called = AsyncMock()

        async def service_callback(namespace, domain, name, data):
            await called(namespace, domain, name, data)
            if name == "fail":
                raise ValueError("private failure")
            if name == "timeout":
                raise TimeoutError("uncertain")

        for namespace, name in (("default", "safe"), ("other", "private"), ("default", "fail"), ("default", "timeout")):
            ad.services.register_service(namespace, "example", name, service_callback, silent=True)
        for name in ("safe", "fail", "timeout"):
            ad.services.set_external_service_policy("default", "example", name, PUBLIC)

        async with client.ws_connect("/stream") as socket:
            hello = await request(socket, "hello", {"client_name": "client", "token": caller})
            assert "admin_services_v1" in hello["data"]["features"]
            visible = await request(socket, "get_services", {"admin_v1": True})
            assert {(item["namespace"], item["service"]) for item in visible["data"]} == {("default", "safe"), ("default", "fail"), ("default", "timeout")}
            assert all(item["can_call"] for item in visible["data"])
            assert (await request(socket, "get_services"))["error_code"] == "forbidden"
            payload = {"admin_v1": True, "namespace": "default", "domain": "example", "service": "safe", "data": {"service": "literal", "nested": [1, {"x": None}]}}
            result = await request(socket, "call_service", payload)
            assert result["data"] == {"outcome": "success", "result": None}
            assert called.await_args.args[3] == {"service": "literal", "nested": [1, {"x": None}]}
            assert "data" not in result["request"]
            payload["service"] = "fail"
            failed = await request(socket, "call_service", payload)
            assert failed["data"] == {"outcome": "failed", "result": None}
            assert "private failure" not in str(failed)
            payload["service"] = "timeout"
            assert (await request(socket, "call_service", payload))["data"]["outcome"] == "unknown"
            payload["service"] = "private"
            payload["namespace"] = "other"
            assert (await request(socket, "call_service", payload))["error_code"] == "forbidden"
            assert called.await_count == 3
            payload.update(namespace="default", service="safe", data={"namespace": "other"})
            assert (await request(socket, "call_service", payload))["error_code"] == "forbidden"
            payload["data"] = {"__name": "untrusted"}
            assert (await request(socket, "call_service", payload))["error_code"] == "invalid_argument"
            assert called.await_count == 3

        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "reader", "token": reader}))["response_success"]
            assert (await request(socket, "get_services", {"admin_v1": True}))["data"] == []

        _, cookie = await ad.auth.login("admin", "x" * 15)
        client.session.cookie_jar.update_cookies({"ad_session": cookie}, response_url=client.make_url("/"))
        async with client.ws_connect("/stream", headers={"Origin": str(client.make_url("/")).rstrip("/")}) as socket:
            assert (await request(socket, "hello", {"client_name": "admin"}))["response_success"]
            visible = await request(socket, "get_services", {"admin_v1": True})
            assert len(visible["data"]) == 4


async def test_negotiated_hass_acknowledgements_and_metadata(tmp_path):
    from appdaemon.plugins.hass.hassplugin import HassPlugin

    async with server(tmp_path) as (ad, _, client):
        token = await make_token(ad.auth, "caller", {"service.call"})
        plugin = HassPlugin.__new__(HassPlugin)
        plugin.config = MagicMock(namespace="default")
        plugin.connect_event = asyncio.Event()
        plugin.logger = MagicMock()
        plugin.services = {"light": {"turn_on": {"description": "Turn on", "fields": {"brightness": {"description": "Level"}}}}}
        plugin.websocket_send_json = AsyncMock()
        ad.plugins.get_plugin_object.return_value = plugin
        ad.services.register_service("default", "light", "turn_on", plugin.call_plugin_service, silent=True)
        ad.services.set_external_service_policy("default", "light", "turn_on", PUBLIC)

        @wraps(plugin.call_plugin_service)
        async def wrapped(*args, **kwargs):
            return await plugin.call_plugin_service(*args, **kwargs)

        ad.services.register_service("default", "light", "wrapped", wrapped, silent=True)
        ad.services.set_external_service_policy("default", "light", "wrapped", PUBLIC)
        payload = {"admin_v1": True, "namespace": "default", "domain": "light", "service": "turn_on", "data": {}}
        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            visible = await request(socket, "get_services", {"admin_v1": True})
            assert visible["data"][0]["metadata"] == plugin.services["light"]["turn_on"]
            assert (await request(socket, "call_service", payload))["data"]["outcome"] == "unknown"
            plugin.websocket_send_json.assert_not_awaited()
            plugin.connect_event.set()
            plugin.websocket_send_json.return_value = {"success": True, "ad_status": "OK", "result": None}
            assert (await request(socket, "call_service", payload))["data"]["outcome"] == "success"
            plugin.websocket_send_json.return_value = {"success": False, "ad_status": "OK"}
            assert (await request(socket, "call_service", payload))["data"]["outcome"] == "rejected"
            plugin.websocket_send_json.return_value = {"success": False, "ad_status": "TIMEOUT"}
            assert (await request(socket, "call_service", payload))["data"]["outcome"] == "unknown"
            plugin.websocket_send_json.return_value = {"success": True, "ad_status": "OK", "result": None}
            payload["service"] = "wrapped"
            assert (await request(socket, "call_service", payload))["data"]["outcome"] == "unknown"


async def test_outbound_event_classification_and_producer_provenance(tmp_path):
    async with server(tmp_path) as (ad, http, client):
        token = await make_token(ad.auth, "listener", {"event.listen"})
        producer = ad.events.register_external_event("default", "safe_event")
        with pytest.raises(ValueError):
            ad.events.register_external_event("default", "state_changed")
        for administrative_event in ("service_registered", "plugin_started", "appd_started", "call_service"):
            with pytest.raises(ValueError):
                ad.events.register_external_event("default", administrative_event)
        async with client.ws_connect("/stream") as socket:
            assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
            assert (await request(socket, "listen_event", {"namespace": "*", "event": "*"}))["response_success"]
            handler = next(iter(http.stream.handlers.values()))
            handler._respond = AsyncMock()
            payload = {"namespace": "default", "event_type": "safe_event", "data": {"message": "safe"}}
            await handler._event(payload)
            await handler._event(payload, object())
            assert handler._respond.await_count == 0
            await handler._event(payload, producer)
            assert handler._respond.await_count == 1
            for event in (
                {"namespace": "default", "event_type": "state_changed", "data": {"entity_id": "sensor.x"}},
                {"namespace": "admin", "event_type": "__AD_LOG_EVENT", "data": {"message": "secret"}},
                {"namespace": "admin", "event_type": "safe_event", "data": {"message": "secret"}},
            ):
                await handler._event(event, producer)
            with patch.object(ad.events, "is_classified_producer", return_value=True):
                await handler._event({"namespace": "default", "event_type": "service_registered", "data": {}}, producer)
            assert handler._respond.await_count == 1
            await ad.events.fire_event("default", "safe_event", message="untrusted")
            await asyncio.sleep(0.1)
            assert handler._respond.await_count == 1
            await producer.emit({"message": "trusted"})
            await asyncio.sleep(0.1)
            assert handler._respond.await_count == 2


async def test_runtime_authorization_does_not_query_per_delivery(tmp_path):
    async with server(tmp_path) as (ad, http, client):
        token = await make_token(ad.auth, "listener", {"state.read", "event.listen", "logs.read"})
        producer = ad.events.register_external_event("default", "safe_event")
        sockets = [await client.ws_connect("/stream") for _ in range(2)]
        try:
            for socket in sockets:
                assert (await request(socket, "hello", {"client_name": "client", "token": token}))["response_success"]
                assert (await request(socket, "listen_state", {"namespace": "*", "entity_id": "*"}))["response_success"]
                assert (await request(socket, "listen_event", {"namespace": "*", "event": "*"}))["response_success"]
            handlers = list(http.stream.handlers.values())
            for handler in handlers:
                handler._respond = AsyncMock()
            statements = []

            def count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
                statements.append(statement)

            engine = ad.storage.engine.sync_engine
            sqlalchemy_event.listen(engine, "before_cursor_execute", count_sql)
            try:
                for _ in range(5):
                    for handler in handlers:
                        await handler._event({"namespace": "default", "event_type": "state_changed", "data": {"entity_id": "sensor.x"}})
                        await handler._event({"namespace": "default", "event_type": "safe_event", "data": {}}, producer)
                        await handler._event({"namespace": "admin", "event_type": "__AD_LOG_EVENT", "data": {}})
                        await handler._request({"request_type": "get_state", "request_id": "state"})
            finally:
                sqlalchemy_event.remove(engine, "before_cursor_execute", count_sql)
            assert statements == []
            assert all(handler._respond.await_count == 20 for handler in handlers)
        finally:
            await asyncio.gather(*(socket.close() for socket in sockets))


async def test_application_and_extension_routes_default_to_admin(tmp_path):
    async with server(tmp_path) as (ad, http, client):
        token = await make_token(ad.auth, "reader", {"state.read"})
        endpoint = AsyncMock(return_value=({"ok": True}, 200))

        async def endpoint_callback(*args, **kwargs):
            return await endpoint(*args, **kwargs)

        handle = await http.register_endpoint(endpoint_callback, "example", "app")
        response = await client.get("/api/appdaemon/example", headers=headers(token))
        assert response.status == 403
        endpoint.assert_not_awaited()
        http.set_external_endpoint_policy("app", handle, capabilities("state.read"))
        assert (await client.get("/api/appdaemon/example", headers=headers(token))).status == 200
        endpoint.assert_awaited_once()
        http.set_external_endpoint_policy("app", handle, PUBLIC)
        assert (await client.get("/api/appdaemon/example")).status == 200
        assert (await client.get("/api/appdaemon/example", headers=headers("invalid"))).status == 401

        route = AsyncMock(side_effect=lambda request, args: web.Response(text="ok"))
        route_handle = await http.register_route(route, "example", "app")
        assert (await client.get("/app/example", headers=headers(token))).status == 403
        route.assert_not_awaited()
        http.set_external_endpoint_policy("app", route_handle, capabilities("state.read"), route=True)
        assert (await client.get("/app/example", headers=headers(token))).status == 200
        route.assert_awaited_once()
        http.set_external_endpoint_policy("app", route_handle, PUBLIC, route=True)
        assert (await client.get("/app/example")).status == 200
        assert (await client.get("/extensions/test/restricted", headers=headers(token))).status == 403
        ad.extension_callback.assert_not_awaited()
        assert (await client.get("/extensions/test/read", headers=headers(token))).status == 200
        assert (await client.get("/extensions/test/public")).status == 200
        assert ad.extension_callback.await_count == 2
