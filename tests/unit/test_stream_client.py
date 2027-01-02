import asyncio
import gc
import sys
from contextlib import asynccontextmanager
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from appdaemon import stream_client
from appdaemon.stream_client import (
    UNSOLICITED_QUEUE_SIZE,
    AuthenticationError,
    ConnectionError,
    InvalidArgumentError,
    ProtocolError,
    RemoteOperationError,
    StreamClient,
    TimeoutError,
    build_stream_url,
    validate_server_url,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@asynccontextmanager
async def stream_server(handler):
    app = web.Application()
    app.router.add_get("/stream", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def success(request, data):
    return {
        "response_type": request["request_type"],
        "response_id": request["request_id"],
        "response_success": True,
        "data": data,
        "request": request,
    }


async def handshake(socket, request):
    await socket.send_json(success(request, {"version": "5.0.0", "stream_version": 1}))


async def test_successful_handshake_and_request():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            request_data = message.json()
            if request_data["request_type"] == "hello":
                assert request_data["data"]["client_name"] == "independent-client"
                await handshake(socket, request_data)
            else:
                await socket.send_json(success(request_data, {"ok": True}))
        return socket

    async with stream_server(handler) as url, StreamClient(url, client_name="independent-client") as client:
        assert client.server_version == "5.0.0"
        assert client.stream_version == 1
        assert client.features == frozenset()
        assert await client.request("get_state") == {"ok": True}


async def test_feature_discovery_and_clear_on_close():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await socket.send_json(success(message.json(), {"version": "5.0.0", "features": ["auth_management_uuid_v1"]}))
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        async with client:
            assert client.features == {"auth_management_uuid_v1"}
        assert not client.features


@pytest.mark.parametrize("features", ["auth_management_uuid_v1", [1], None])
async def test_malformed_hello_features_are_rejected(features):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await socket.send_json(success(message.json(), {"version": "5.0.0", "features": features}))
        return socket

    async with stream_server(handler) as url:
        with pytest.raises(ProtocolError, match="features"):
            await StreamClient(url).connect()


async def test_import_and_use_without_cli_modules():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                assert data["data"]["client_name"] == "appdaemon-stream-client"
                await handshake(socket, data)
            else:
                await socket.send_json(success(data, {"ok": True}))
        return socket

    program = """
import asyncio
import sys
from appdaemon.stream_client import StreamClient

def check_imports():
    assert not any(name == "appdaemon.adctl" or name.startswith("appdaemon.adctl.")
                   or name == "typer" or name.startswith("typer.")
                   or name == "rich" or name.startswith("rich.") for name in sys.modules)

async def main():
    check_imports()
    async with StreamClient(sys.argv[1]) as client:
        assert await client.request("test") == {"ok": True}
    check_imports()

asyncio.run(main())
"""
    async with stream_server(handler) as url:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            program,
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
        assert process.returncode == 0, (stdout, stderr)


@pytest.mark.parametrize(
    "url",
    [
        "http://user:password@example.com",
        "http://example.com?token=secret",
        "http://example.com#fragment",
        "ftp://example.com",
        "http://example.com:bad",
        "http://[invalid",
        "https://example.com/proxy;token=SYNTHETIC_SECRET",
        "https://example.com/proxy%3Btoken=SYNTHETIC_SECRET",
        "https://example.com/proxy%253btoken=SYNTHETIC_SECRET/path",
    ],
)
async def test_rejects_unsafe_or_malformed_urls(url):
    with pytest.raises(InvalidArgumentError):
        validate_server_url(url)
    with pytest.raises(InvalidArgumentError):
        StreamClient(url)


async def test_url_validation_preserves_reverse_proxy_prefix():
    assert build_stream_url("https://example.com/appdaemon") == "wss://example.com/appdaemon/stream"
    assert build_stream_url("http://localhost:5050") == "ws://localhost:5050/stream"
    assert build_stream_url("https://example.com/appdaemon/stream") == "wss://example.com/appdaemon/stream"


@pytest.mark.parametrize("client_name", ["", "  ", None])
async def test_invalid_client_names_are_rejected(client_name):
    with pytest.raises(InvalidArgumentError, match="Client name"):
        StreamClient("http://localhost:5050", client_name=client_name)


async def test_legacy_handshake_infers_protocol_version_one():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await socket.send_json(success(message.json(), {"version": "4.5.0"}))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        assert client.server_version == "4.5.0"
        assert client.stream_version == 1
        assert client.has_capability("state.read") is None


@pytest.mark.ci
async def test_legacy_unavailable_request_is_not_a_connection_failure():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await socket.send_json(success(data, {"version": "4.6.1"}))
            else:
                await socket.send_json(
                    {
                        "response_type": data["request_type"],
                        "response_id": data["request_id"],
                        "response_success": False,
                        "response_error": "unavailable request",
                        "request": data,
                    }
                )
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        with pytest.raises(RemoteOperationError) as error:
            await client.get_auth_context()
        assert error.value.code == "unsupported_operation"
        assert client.has_capability("state.read") is None


@pytest.mark.ci
@pytest.mark.parametrize(
    ("code", "text", "expected_code"),
    [
        ("invalid_argument", "unauthorized value", "invalid_argument"),
        ("unavailable", "unavailable request", "unavailable"),
        ("unsupported_operation", "not implemented", "unsupported_operation"),
        (None, "invalid request", "invalid_argument"),
        (None, "other server failure", "remote_error"),
    ],
)
async def test_remote_errors_are_not_misclassified_as_connection_or_authentication(code, text, expected_code):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
            else:
                response = {
                    "response_type": data["request_type"],
                    "response_id": data["request_id"],
                    "response_success": False,
                    "response_error": text,
                }
                if code is not None:
                    response["error_code"] = code
                await socket.send_json(response)
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        with pytest.raises(RemoteOperationError) as error:
            await client.request("test")
        assert error.value.code == expected_code


async def test_token_never_accepts_legacy_handshake_or_falls_back():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            assert data["data"] == {
                "client_name": "appdaemon-stream-client",
                "token": "test-token",
                "features": ["config_management_v1"],
            }
            await handshake(socket, data)
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url, token="test-token")
        with pytest.raises(AuthenticationError, match="did not confirm"):
            await client.connect()
        assert client.auth_context is None
        with pytest.raises(InvalidArgumentError):
            StreamClient(url, token="test-token", password="legacy")


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"auth_method": "session"}, None),
        ({"auth_method": "session", "capabilities": []}, False),
        ({"auth_method": "session", "is_administrator": True, "capabilities": []}, True),
    ],
)
async def test_auth_metadata_capability_semantics(metadata, expected):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await socket.send_json(success(message.json(), {"version": "5.0.0", "auth": metadata}))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        assert client.has_capability("state.read") is expected


@pytest.mark.parametrize(
    "metadata",
    [
        {"capabilities": ["state.read", 42]},
        {"is_administrator": "yes"},
        {"auth_method": "access_token", "is_administrator": True},
    ],
)
async def test_malformed_auth_metadata_is_rejected(metadata):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await socket.send_json(success(message.json(), {"version": "5.0.0", "auth": metadata}))
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        with pytest.raises(ProtocolError, match="metadata"):
            await client.connect()
        assert client.auth_context is None


async def test_auth_metadata_cleared_on_connection_loss():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        message = await socket.receive_json()
        await socket.send_json(success(message, {"version": "5.0.0", "auth": {"capabilities": ["state.read"]}}))
        await asyncio.sleep(0.1)
        await socket.close()
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        await client.connect()
        assert client.has_capability("state.read") is True
        await asyncio.wait_for(client._closed_event.wait(), timeout=2)
        assert client.auth_context is None
        assert client.has_capability("state.read") is None


async def test_out_of_order_concurrent_responses_are_correlated():
    requests = []

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
                continue
            requests.append(data)
            if len(requests) == 2:
                await socket.send_json(
                    {
                        "response_type": "stale",
                        "response_id": "unknown-request-id",
                        "response_success": True,
                        "data": None,
                    }
                )
                for pending in reversed(requests):
                    await socket.send_json(success(pending, pending["request_type"]))
                await socket.send_json(success(requests[0], "duplicate"))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        assert await asyncio.gather(client.request("first"), client.request("second")) == [
            "first",
            "second",
        ]
        assert not client._pending


async def test_unsolicited_messages_are_independent_from_responses():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
                continue
            await socket.send_json({"response_type": "event", "response_id": "subscription-1", "data": {"event": "tick"}})
            await socket.send_json({"response_type": "state_changed", "response_id": None, "data": {"entity_id": "sensor.test"}})
            await socket.send_json(success(data, {"done": True}))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        assert await client.request("get_state") == {"done": True}
        assert (await client.next_event())["response_type"] == "event"
        assert (await client.next_event())["response_type"] == "state_changed"


async def test_unsolicited_queue_is_bounded_and_drops_oldest():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
                continue
            for index in range(UNSOLICITED_QUEUE_SIZE + 2):
                await socket.send_json({"response_type": "event", "response_id": None, "data": {"index": index}})
            await socket.send_json(success(data, True))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        assert await client.request("subscribe") is True
        assert client.dropped_events == 2
        assert (await client.next_event())["data"]["index"] == 2


async def test_timed_out_and_late_responses_do_not_leak_pending_requests():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)

        async def late_response(data):
            await asyncio.sleep(0.06)
            await socket.send_json(success(data, "late"))

        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
            elif data["request_type"] == "slow":
                asyncio.create_task(late_response(data))
            else:
                await socket.send_json(success(data, "fast"))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        with pytest.raises(TimeoutError):
            await client.request("slow", timeout=0.01)
        assert not client._pending
        await asyncio.sleep(0.08)
        assert await client.request("fast") == "fast"
        assert not client._pending


async def test_cancelled_request_is_removed_and_late_reply_is_ignored():
    received = asyncio.Event()

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)

        async def delayed(data):
            await asyncio.sleep(0.04)
            await socket.send_json(success(data, "late"))

        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
            elif data["request_type"] == "cancel-me":
                received.set()
                asyncio.create_task(delayed(data))
            else:
                await socket.send_json(success(data, "ok"))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        task = asyncio.create_task(client.request("cancel-me"))
        await received.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not client._pending
        await asyncio.sleep(0.05)
        assert await client.request("after-cancel") == "ok"


async def test_disconnect_fails_all_outstanding_requests_and_cleans_up():
    received = asyncio.Event()
    requests = []

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
                continue
            requests.append(data)
            if len(requests) == 2:
                received.set()
                await socket.close()
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        await client.connect()
        tasks = [asyncio.create_task(client.request(name)) for name in ("one", "two")]
        await received.wait()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, ConnectionError) for result in results)
        assert not client._pending
        assert client.session is None
        assert client.socket is None
        await client.close()
        await client.close()


async def test_authentication_rejection_cleans_up_failed_context_entry():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            await socket.send_json(
                {
                    "response_type": "hello",
                    "response_id": data["request_id"],
                    "response_success": False,
                    "response_error": "authorization failed",
                    "request": data,
                }
            )
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url, password="not-logged")
        with pytest.raises(AuthenticationError):
            await client.connect()
        assert client.session is None
        assert client.socket is None
        await client.close()


@pytest.mark.parametrize(
    "send_message",
    [
        lambda socket, data: socket.send_str("{"),
        lambda socket, data: socket.send_json([1, 2]),
        lambda socket, data: socket.send_json({"response_type": "hello", "response_id": data["request_id"], "response_success": True}),
        lambda socket, data: socket.send_json(
            {
                "response_type": "hello",
                "response_id": data["request_id"],
                "response_success": True,
                "data": {"version": "5.0.0", "stream_version": 99},
            }
        ),
    ],
)
async def test_malformed_or_unsupported_handshake_cleans_up(send_message):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await send_message(socket, message.json())
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        with pytest.raises(ProtocolError):
            await client.connect()
        assert client.session is None
        assert client.socket is None


async def test_connection_refusal_has_connection_error_and_no_resources():
    unused = await asyncio.start_server(lambda reader, writer: None, "127.0.0.1", 0)
    port = unused.sockets[0].getsockname()[1]
    unused.close()
    await unused.wait_closed()

    client = StreamClient(f"http://127.0.0.1:{port}", timeout=0.1)
    with pytest.raises(ConnectionError):
        await client.connect()
    assert client.session is None
    assert client.socket is None


async def test_connection_timeout_is_exit_code_eight():
    entered = asyncio.Event()

    async def handler(request):
        entered.set()
        await asyncio.sleep(0.2)
        return web.Response(text="not a websocket")

    async with stream_server(handler) as url:
        client = StreamClient(url, timeout=0.03)
        with pytest.raises(TimeoutError):
            await client.connect()
        assert entered.is_set()
        assert client.session is None
        assert client.socket is None


async def test_cancellation_during_handshake_closes_transport():
    hello_received = asyncio.Event()

    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            hello_received.set()
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        task = asyncio.create_task(client.connect())
        await hello_received.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.session is None
        assert client.socket is None


async def test_cancellation_during_connection_establishment_closes_session():
    request_started = asyncio.Event()
    release_handshake = asyncio.Event()

    async def handler(request):
        request_started.set()
        await release_handshake.wait()
        return web.Response(text="upgrade withheld")

    async with stream_server(handler) as url:
        client = StreamClient(url, timeout=1)
        task = asyncio.create_task(client.connect())
        await request_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.session is None
        assert client.socket is None
        release_handshake.set()


@pytest.mark.parametrize("malformed", ["not-json", [1], {"response_type": "bad"}])
async def test_malformed_stream_messages_fail_requests(malformed):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
            elif malformed == "not-json":
                await socket.send_str("{")
            else:
                await socket.send_json(malformed)
        return socket

    async with stream_server(handler) as url:
        client = StreamClient(url)
        await client.connect()
        with pytest.raises(ProtocolError):
            await client.request("get_state")
        assert not client._pending
        await client.close()


async def test_request_timeout_is_validated():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        with pytest.raises(InvalidArgumentError):
            await client.request("get_state", timeout=0)


async def test_request_deadline_and_close_cover_send_lock():
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            assert data["request_type"] == "hello"
            await handshake(socket, data)
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        errors = []
        loop.set_exception_handler(lambda _, context: errors.append(context))
        await client._send_lock.acquire()
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(client.request("slow", timeout=0.03), 1)
            assert not client._pending

            task = asyncio.create_task(client.request("blocked", timeout=10))
            await asyncio.sleep(0)
            await client.close()
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(task, 1)
            assert not client._pending
            del task
            gc.collect()
            await asyncio.sleep(0)
            assert not [error for error in errors if "never retrieved" in error.get("message", "")]
        finally:
            client._send_lock.release()
            loop.set_exception_handler(previous_handler)


async def test_deadline_is_shared_by_send_and_response(monkeypatch):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            data = message.json()
            if data["request_type"] == "hello":
                await handshake(socket, data)
            else:
                await asyncio.sleep(0.08)
                if not socket.closed:
                    await socket.send_json(success(data, True))
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        original = client.socket.send_json

        async def delayed_send(data):
            await asyncio.sleep(0.08)
            await original(data)

        monkeypatch.setattr(client.socket, "send_json", delayed_send)
        started = asyncio.get_running_loop().time()
        with pytest.raises(TimeoutError):
            await client.request("slow", timeout=0.12)
        assert asyncio.get_running_loop().time() - started < 0.19
        assert not client._pending


async def test_close_cancels_stalled_send_and_wakes_event_waiters(monkeypatch):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await handshake(socket, message.json())
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        started = asyncio.Event()

        async def stalled_send(data):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(client.socket, "send_json", stalled_send)
        sending = asyncio.create_task(client.request("slow", timeout=10))
        waiting = asyncio.create_task(client.next_event(timeout=10))
        await started.wait()
        await client.close()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(sending, 1)
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(waiting, 1)
        with pytest.raises(ConnectionError):
            await client.next_event(timeout=0.01)
        assert not client._pending


async def test_events_queued_before_close_can_be_drained():
    client = StreamClient("http://localhost")
    client._events.put_nowait({"response_type": "event", "data": {"event": "last"}})
    await client.close()
    assert (await client.next_event())["data"]["event"] == "last"
    with pytest.raises(ConnectionError):
        await client.next_event()


async def test_uncooperative_send_does_not_prevent_timeout_or_cleanup(monkeypatch):
    async def handler(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await handshake(socket, message.json())
        return socket

    async with stream_server(handler) as url, StreamClient(url) as client:
        release = asyncio.Event()
        finished = asyncio.Event()

        async def stalled_send(data):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
            finally:
                finished.set()

        monkeypatch.setattr(client.socket, "send_json", stalled_send)
        monkeypatch.setattr(stream_client, "TRANSPORT_CLOSE_TIMEOUT", 0.05)
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(client.request("slow", timeout=0.02), 1)
            assert client.session is None
            assert not client._pending
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), 1)


async def test_unexpected_connect_failure_closes_session():
    async def fail(*args, **kwargs):
        raise RuntimeError("unexpected setup failure")

    client = StreamClient("http://localhost:5050")
    with patch.object(aiohttp.ClientSession, "ws_connect", fail), pytest.raises(RuntimeError):
        await client.connect()
    assert client.session is None
    assert client.socket is None


async def test_close_during_connection_setup_closes_late_socket(monkeypatch):
    class Socket:
        closed = False

        async def close(self):
            self.closed = True

    started = asyncio.Event()
    release = asyncio.Event()
    socket = Socket()

    async def delayed_connect(*args, **kwargs):
        started.set()
        await release.wait()
        return socket

    client = StreamClient("http://localhost")
    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", delayed_connect)
    connecting = asyncio.create_task(client.connect())
    await started.wait()
    await client.close()
    release.set()
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(connecting, 1)
    assert socket.closed
    assert client.session is None and client.socket is None


async def test_reader_cleanup_survives_overlapping_close(monkeypatch):
    class Socket:
        closed = False

        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def receive(self):
            raise OSError("read failure")

        async def close(self):
            self.started.set()
            await self.release.wait()
            self.closed = True

    class Session:
        closed = False

        async def close(self):
            self.closed = True

    socket, session = Socket(), Session()
    client = StreamClient("http://localhost")
    client.socket, client.session, client._closing = socket, session, False
    client._closed_event.clear()
    client._reader_task = asyncio.create_task(client._read_messages())
    await socket.started.wait()
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    assert client.socket is socket
    socket.release.set()
    await asyncio.wait_for(closing, 1)
    assert socket.closed and session.closed
    assert client.socket is None and client.session is None


async def test_cancelled_close_delegates_cleanup():
    class Socket:
        closed = False

        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def close(self):
            self.started.set()
            await self.release.wait()
            self.closed = True

    socket = Socket()
    client = StreamClient("http://localhost")
    client.socket = socket
    closing = asyncio.create_task(client.close())
    await socket.started.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert client.socket is socket
    socket.release.set()
    await asyncio.wait_for(client.close(), 1)
    assert socket.closed and client.socket is None


async def test_interrupted_socket_close_keeps_ownership_for_retry(monkeypatch):
    class Socket:
        closed = False

        def __init__(self):
            self.release = asyncio.Event()

        async def close(self):
            await self.release.wait()
            self.closed = True

    socket = Socket()
    client = StreamClient("http://localhost")
    client.socket = socket
    monkeypatch.setattr(stream_client, "TRANSPORT_CLOSE_TIMEOUT", 0.02)
    await asyncio.wait_for(client.close(), 1)
    assert client.socket is socket
    socket.release.set()
    await asyncio.wait_for(client.close(), 1)
    assert socket.closed and client.socket is None


async def test_uncooperative_socket_close_is_bounded_and_can_be_retried(monkeypatch):
    class Socket:
        closed = False

        def __init__(self):
            self.release = asyncio.Event()
            self.finished = asyncio.Event()

        async def close(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await self.release.wait()
            self.closed = True
            self.finished.set()

    socket = Socket()
    client = StreamClient("http://localhost")
    client.socket = socket
    monkeypatch.setattr(stream_client, "TRANSPORT_CLOSE_TIMEOUT", 0.02)
    try:
        await asyncio.wait_for(client.close(), 1)
        assert client.socket is socket
    finally:
        socket.release.set()
        await asyncio.wait_for(socket.finished.wait(), 1)
        await client.close()
    assert client.socket is None
