import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.auth import AuthManager
from appdaemon.stream.adstream import ADStream

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
    pytest.mark.asyncio,
]


def _make_stream():
    ad = MagicMock()
    ad.http.password = None
    ad.auth = AuthManager(ad)
    ad.auth.configure_legacy(None, 4)
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.get_access.return_value = MagicMock()
    disconnected = asyncio.Event()

    async def process_event(namespace, data):
        if data.get("event_type") == "stream_disconnected":
            disconnected.set()

    ad.events.process_event = AsyncMock(side_effect=process_event)
    app = web.Application()
    stream = ADStream(ad, app, "ws")
    return app, stream, disconnected


async def test_failed_handshake_removes_handler():
    app, stream, _ = _make_stream()
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/stream")
        assert resp.status == 400

    assert stream.handlers == {}


async def test_normal_websocket_connect_and_disconnect():
    app, stream, disconnected = _make_stream()
    async with TestClient(TestServer(app)) as client:
        async with client.ws_connect("/stream") as ws:
            assert len(stream.handlers) == 1
            await ws.close()
        await asyncio.wait_for(disconnected.wait(), timeout=2)

    assert stream.handlers == {}
