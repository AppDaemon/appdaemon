import asyncio
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
import sockjs
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon import utils
from appdaemon.stream.adstream import ADStream
from appdaemon.stream.socketio_handler import NameSpace, SocketIOStream
from appdaemon.stream.sockjs_handler import SockJSHandler
from appdaemon.stream.ws_handler import WSStream

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


@asynccontextmanager
async def stream_client(password):
    ad = MagicMock()
    ad.http.password = password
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
            "data": {"version": utils.__version__, "stream_version": 1},
            "request": hello,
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
            "request": hello,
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
            "data": {"version": utils.__version__, "stream_version": 1},
            "request": hello,
        }


async def test_stream_debug_logs_never_include_credentials(caplog):
    logger = logging.getLogger("stream-credential-test")
    ad = MagicMock()
    ad.logging.get_child.return_value = logger
    ad.logging.get_access.return_value = logger
    ad.http.password = "PASSWORD_SECRET"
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
            assert response["request"] == hello
    for secret in ("PASSWORD_SECRET", "COOKIE_SECRET", "TOKEN_SECRET", "AUTH_SECRET"):
        assert secret not in caplog.text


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
