import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
import sockjs
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon import utils
from appdaemon.auth import AuthManager
from appdaemon.storage import Storage
from appdaemon.stream.adstream import ADStream
from appdaemon.stream.socketio_handler import NameSpace, SocketIOStream
from appdaemon.stream.sockjs_handler import SockJSHandler
from appdaemon.stream.ws_handler import WSStream

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


@asynccontextmanager
async def stream_client(password):
    ad = MagicMock()
    ad.stopping = False
    ad.run_in_executor = AsyncMock(side_effect=asyncio.to_thread)
    ad.http.password = password
    ad.auth = AuthManager(ad)
    ad.auth.configure_legacy(password, 4)
    ad.loop = asyncio.get_running_loop()
    ad.executor = None
    ad.events.process_event = AsyncMock()
    ad.services.list_services.return_value = [{"namespace": "default", "domain": "test", "service": "ping"}]
    app = web.Application()
    ADStream(ad, app, "ws")
    async with TestClient(TestServer(app)) as client, client.ws_connect("/stream") as socket:
        yield socket


def cookie(password):
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()


@pytest.mark.parametrize("authentication", ["none", "password", "cookie"])
async def test_hello_version_and_subsequent_requests(authentication):
    password = None if authentication == "none" else "secret"
    data = {"client_name": "test client"}
    if authentication == "password":
        data["password"] = "secret"
    elif authentication == "cookie":
        data["cookie"] = cookie("secret")
    hello = {"request_type": "hello", "request_id": "hello-1", "data": data}

    async with stream_client(password) as socket:
        await socket.send_json(hello)
        response = await socket.receive_json(timeout=5)
        assert response == {
            "response_type": "hello",
            "response_id": "hello-1",
            "response_success": True,
            "data": {"version": utils.__version__, "stream_version": 1, "features": ["ui_contributions"]},
            "request": {"request_type": "hello", "request_id": "hello-1"},
        }
        assert type(response["data"]["stream_version"]) is int

        services = {"request_type": "get_services", "request_id": "services-1", "data": {}}
        await socket.send_json(services)
        assert await socket.receive_json(timeout=5) == {
            "response_type": "get_services",
            "response_id": "services-1",
            "response_success": True,
            "data": [{"namespace": "default", "domain": "test", "service": "ping"}],
            "request": services,
        }

        listen = {
            "request_type": "listen_event",
            "request_id": "listen-1",
            "data": {"namespace": "default", "event": "test_event", "handle": "subscription-1"},
        }
        await socket.send_json(listen)
        assert await socket.receive_json(timeout=5) == {
            "response_type": "listen_event",
            "response_id": "listen-1",
            "response_success": True,
            "data": "subscription-1",
            "request": listen,
        }
        cancel = {"request_type": "cancel_listen_event", "request_id": "cancel-1", "data": {"handle": "subscription-1"}}
        await socket.send_json(cancel)
        assert await socket.receive_json(timeout=5) == {
            "response_type": "cancel_listen_event",
            "response_id": "cancel-1",
            "response_success": True,
            "data": True,
            "request": cancel,
        }


@pytest.mark.parametrize("authentication", ["missing", "password", "cookie"])
async def test_hello_rejects_invalid_credentials(authentication):
    data = {"client_name": "test client"}
    if authentication == "password":
        data["password"] = "wrong"
    elif authentication == "cookie":
        data["cookie"] = cookie("wrong")
    hello = {"request_type": "hello", "request_id": "hello-1", "data": data}

    async with stream_client("secret") as socket:
        await socket.send_json(hello)
        assert await socket.receive_json(timeout=5) == {
            "response_type": "hello",
            "response_id": "hello-1",
            "response_success": False,
            "response_error": "Error handling HTTP request: authorization failed",
            "request": {"request_type": "hello", "request_id": "hello-1"},
        }
        request = {"request_type": "get_services", "request_id": "services-1", "data": {}}
        await socket.send_json(request)
        assert await socket.receive_json(timeout=5) == {
            "response_type": "get_services",
            "response_id": "services-1",
            "response_success": False,
            "response_error": "Error handling HTTP request: unauthorized",
            "request": request,
        }


async def test_hello_without_request_id_still_returns_data():
    hello = {"request_type": "hello", "data": {"client_name": "test client"}}
    async with stream_client(None) as socket:
        await socket.send_json(hello)
        assert await socket.receive_json(timeout=5) == {
            "response_type": "hello",
            "response_success": True,
            "data": {"version": utils.__version__, "stream_version": 1, "features": ["ui_contributions"]},
            "request": {"request_type": "hello"},
        }


async def test_stream_debug_logs_never_include_credentials(caplog):
    logger = logging.getLogger("stream-credential-test")
    ad = MagicMock()
    ad.logging.get_child.return_value = logger
    ad.logging.get_access.return_value = logger
    ad.http.password = "PASSWORD_SECRET"
    ad.auth = AuthManager(ad)
    ad.auth.configure_legacy("PASSWORD_SECRET", 4)
    ad.events.process_event = AsyncMock()
    app = web.Application()
    ADStream(ad, app, "ws")
    hello = {
        "request_type": "hello",
        "request_id": "hello",
        "data": {
            "client_name": "PASSWORD_SECRET",
            "password": "PASSWORD_SECRET",
            "cookie": "COOKIE_SECRET",
            "nested": {"token": "TOKEN_SECRET", "authorization": "AUTH_SECRET"},
        },
    }
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        async with TestClient(TestServer(app)) as client, client.ws_connect("/stream") as socket:
            await socket.send_json(hello)
            response = await socket.receive_json(timeout=5)
            assert response["request"] == {"request_type": "hello", "request_id": "hello"}
            assert all(secret not in json.dumps(response) for secret in (
                "PASSWORD_SECRET", "COOKIE_SECRET", "TOKEN_SECRET", "AUTH_SECRET"
            ))
    for secret in ("PASSWORD_SECRET", "COOKIE_SECRET", "TOKEN_SECRET", "AUTH_SECRET"):
        assert secret not in caplog.text


async def test_stream_cookie_fallback_context_and_reconnection():
    ad = MagicMock()
    ad.run_in_executor = AsyncMock(side_effect=asyncio.to_thread)
    ad.auth = AuthManager(ad)
    ad.auth.configure_legacy("secret", 4)
    ad.events.process_event = AsyncMock()
    app = web.Application()
    stream = ADStream(ad, app, "ws")
    async with TestClient(TestServer(app)) as client:
        for _ in range(2):
            async with client.ws_connect("/stream") as socket:
                await socket.send_json({
                    "request_type": "hello", "request_id": "1",
                    "data": {"client_name": "client", "password": "wrong", "cookie": cookie("secret")},
                })
                assert (await socket.receive_json(timeout=5))["response_success"]
                handler = next(iter(stream.handlers.values()))
                assert handler.auth_context.principal == "legacy.authenticated"
                assert handler.auth_context.method == "legacy.cookie"
                assert handler.auth_context.user_id is None
                assert not handler.auth_context.has_capability("auth.manage")
                await socket.send_json({
                    "request_type": "hello", "request_id": "2",
                    "data": {"client_name": "client", "password": "wrong"},
                })
                assert (await socket.receive_json(timeout=5))["response_success"]


async def test_malformed_hello_does_not_expose_credentials():
    async with stream_client("secret") as socket:
        await socket.send_json({"request_type": "hello", "request_id": "1", "data": "secret"})
        response = await socket.receive_json(timeout=5)
        assert not response["response_success"]
        assert "secret" not in json.dumps(response)


@pytest.mark.parametrize("value", ["not-a-hash", "$2b$04$short", "$2b$31$" + "a" * 53, "$2b$05$" + "a" * 53])
async def test_stream_rejects_bad_cookie_cost_before_bcrypt(monkeypatch, value):
    checkpw = MagicMock(side_effect=AssertionError("unexpected bcrypt verification"))
    monkeypatch.setattr("appdaemon.auth.bcrypt.checkpw", checkpw)
    async with stream_client("secret") as socket:
        await socket.send_json({
            "request_type": "hello", "request_id": "1",
            "data": {"client_name": "client", "cookie": value},
        })
        assert not (await socket.receive_json(timeout=5))["response_success"]
    checkpw.assert_not_called()


async def test_unexpected_hello_error_does_not_expose_credentials(caplog):
    logger = logging.getLogger("test-stream-auth-error")
    ad = MagicMock()
    ad.logging.get_child.return_value = logger
    ad.auth = AuthManager(ad)
    ad.auth.configure_legacy("secret", 4)
    ad.auth._legacy_password_matches = MagicMock(side_effect=ValueError("private-credential"))
    app = web.Application()
    ADStream(ad, app, "ws")
    with caplog.at_level(logging.ERROR, logger=logger.name):
        async with TestClient(TestServer(app)) as client, client.ws_connect("/stream") as socket:
            await socket.send_json({
                "request_type": "hello", "request_id": "1",
                "data": {"client_name": "client", "password": "private-credential"},
            })
            response = await socket.receive_json(timeout=5)
    assert response["response_error"] == "Unknown authentication error"
    assert "private-credential" not in json.dumps(response)
    assert "private-credential" not in caplog.text
    assert "ValueError" in caplog.text


async def test_stream_does_not_accept_managed_credentials(tmp_path):
    ad = MagicMock()
    ad.run_in_executor = AsyncMock(side_effect=asyncio.to_thread)
    ad.storage = Storage(tmp_path)
    await ad.storage.initialize()
    ad.auth = AuthManager(ad)
    await ad.auth.initialize()
    ad.auth.configure_legacy("secret", 4)
    await ad.auth.create_user("user", "User", password="a long test password")
    _, session = await ad.auth.login("user", "a long test password")
    _, token = await ad.auth.create_access_token((await ad.auth.get_user("user"))["id"], "token", capabilities=set())
    app = web.Application()
    ADStream(ad, app, "ws")
    async with TestClient(TestServer(app)) as client:
        for credential in (session, token):
            for key in ("password", "cookie"):
                async with client.ws_connect("/stream") as socket:
                    await socket.send_json({
                        "request_type": "hello", "request_id": "1",
                        "data": {"client_name": "client", key: credential},
                    })
                    assert not (await socket.receive_json(timeout=5))["response_success"]
    await ad.auth.dispose()
    await ad.storage.dispose()


async def test_failed_hello_does_not_echo_credentials():
    hello = {
        "request_type": "hello",
        "request_id": "hello-1",
        "data": {
            "client_name": "client",
            "password": "INVALID_PASSWORD_SECRET",
            "token": "TOKEN_SECRET",
            "nested": {"cookie": "COOKIE_SECRET"},
        },
        "extra": "EXTRA_SECRET",
    }
    async with stream_client("secret") as socket:
        await socket.send_json(hello)
        response = await socket.receive_json(timeout=5)

    assert response["response_success"] is False
    assert response["request"] == {"request_type": "hello", "request_id": "hello-1"}
    assert all(secret not in json.dumps(response) for secret in (
        "INVALID_PASSWORD_SECRET", "TOKEN_SECRET", "COOKIE_SECRET", "EXTRA_SECRET"
    ))


async def test_transport_diagnostics_do_not_log_payloads_or_environ(caplog, monkeypatch):
    logger = logging.getLogger("transport-credential-test")
    ad = MagicMock()
    ad.logging.get_child.return_value = logger
    ad.logging.get_access.return_value = logger
    adstream = MagicMock()
    adstream.on_connect = AsyncMock()
    adstream.get_handler.return_value._on_message = AsyncMock()
    namespace = NameSpace(adstream, "/stream", ad)
    namespace.emit = AsyncMock(side_effect=TypeError("SEND_SECRET"))
    stream = SocketIOStream(ad, namespace, {"sid": "id"})
    websocket = WSStream(ad, None, on_message=AsyncMock(), on_disconnect=AsyncMock())
    websocket.lock = asyncio.Lock()
    websocket.ws = MagicMock()
    websocket.ws.send_json = AsyncMock(side_effect=TypeError("SEND_SECRET"))
    sockjs_handler = object.__new__(SockJSHandler)
    sockjs_handler.logger = logger
    sockjs_handler.access = logger
    sockjs_handler.ADStream = adstream
    for name in ("MSG_OPEN", "MSG_MESSAGE", "MSG_CLOSED"):
        monkeypatch.setattr(sockjs, name, name, raising=False)
    payload = {"data": {"password": "PASSWORD_SECRET", "nested": {"token": "TOKEN_SECRET"}}}
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        await namespace.on_connect("id", {"HTTP_AUTHORIZATION": "AUTH_SECRET"})
        await namespace.on_down("id", json.dumps(payload))
        await sockjs_handler.sockjshandler(SimpleNamespace(type=sockjs.MSG_MESSAGE, data=json.dumps(payload)), SimpleNamespace(id="id"))
        await stream.sendclient(payload.copy())
        await websocket.sendclient(payload.copy())
    for secret in ("PASSWORD_SECRET", "TOKEN_SECRET", "AUTH_SECRET", "SEND_SECRET"):
        assert secret not in caplog.text


@pytest.mark.parametrize("message_type", [WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR])
async def test_websocket_terminal_messages_disconnect_once(monkeypatch, message_type):
    ad = MagicMock()
    websocket = MagicMock()
    websocket.prepare = AsyncMock()
    websocket.receive = AsyncMock(side_effect=[SimpleNamespace(type=message_type), AssertionError("received again")])
    websocket.close = AsyncMock()
    monkeypatch.setattr(web, "WebSocketResponse", lambda **kwargs: websocket)
    disconnect = AsyncMock()
    stream = WSStream(ad, None, on_message=AsyncMock(), on_disconnect=disconnect)

    await asyncio.wait_for(stream.run(), timeout=1)

    websocket.receive.assert_awaited_once()
    disconnect.assert_awaited_once()
    websocket.close.assert_awaited_once()


async def test_failed_websocket_upgrade_removes_handler(monkeypatch):
    ad = MagicMock()
    ad.auth = AuthManager(ad)
    ad.events.process_event = AsyncMock()
    websocket = MagicMock()
    websocket.prepare = AsyncMock(side_effect=RuntimeError("upgrade failed"))
    monkeypatch.setattr(web, "WebSocketResponse", lambda **kwargs: websocket)
    stream = ADStream(ad, web.Application(), "ws")

    with pytest.raises(RuntimeError, match="upgrade failed"):
        await stream.on_connect(None)

    assert not stream.handlers
    ad.events.process_event.assert_awaited_once()


async def test_disconnect_cleanup_is_idempotent():
    ad = MagicMock()
    ad.auth = AuthManager(ad)
    ad.events.process_event = AsyncMock()
    stream = ADStream(ad, web.Application(), "ws")
    handler = stream._create_handler("client", None)
    stream.handlers[handler.handle] = handler
    handler.subscriptions["state"]["sub"] = {}
    handler.subscriptions["event"]["sub"] = {}

    await handler._on_disconnect()
    await handler._on_disconnect()

    assert not stream.handlers
    assert not handler.subscriptions["state"]
    assert not handler.subscriptions["event"]
    ad.events.process_event.assert_awaited_once()


async def test_websocket_closes_if_disconnect_callback_fails(monkeypatch):
    ad = MagicMock()
    websocket = MagicMock()
    websocket.prepare = AsyncMock()
    websocket.receive = AsyncMock(return_value=SimpleNamespace(type=WSMsgType.CLOSE))
    websocket.close = AsyncMock()
    monkeypatch.setattr(web, "WebSocketResponse", lambda **kwargs: websocket)
    stream = WSStream(
        ad,
        None,
        on_message=AsyncMock(),
        on_disconnect=AsyncMock(side_effect=RuntimeError("disconnect failed")),
    )

    with pytest.raises(RuntimeError, match="disconnect failed"):
        await stream.run()

    websocket.close.assert_awaited_once()
