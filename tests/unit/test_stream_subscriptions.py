import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.auth import AuthManager
from appdaemon.stream.adstream import ADStream
from appdaemon.stream_client import StreamClient

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


@asynccontextmanager
async def stream_server():
    ad = MagicMock()
    ad.stopping = False
    ad.create_task.side_effect = lambda coroutine, **kwargs: asyncio.create_task(coroutine, name=kwargs.get("name"))
    ad.http.password = None
    ad.auth = AuthManager(ad)
    ad.events.process_event = AsyncMock()
    ad.services.list_services.return_value = []
    app = web.Application()
    stream = ADStream(ad, app, "ws")
    async with TestClient(TestServer(app)) as client:
        yield client, stream


async def request(socket, request_type, request_id, data):
    message = {"request_type": request_type, "request_id": request_id, "data": data}
    await socket.send_json(message)
    response = await socket.receive_json(timeout=5)
    assert response["response_id"] == request_id
    assert response["response_success"] is True
    return response["data"]


async def subscribe(socket, kind, handle, namespace, pattern):
    key = "entity_id" if kind == "state" else "event"
    data = {"handle": handle, "namespace": namespace, key: pattern}
    assert await request(socket, f"listen_{kind}", f"request-{handle}", data) == handle


async def dispatch(stream, event):
    previous_tasks = asyncio.all_tasks()
    await stream.process_event(event)
    await asyncio.gather(*(asyncio.all_tasks() - previous_tasks))


async def notifications(socket):
    await socket.send_json({"request_type": "get_services", "request_id": "barrier", "data": {}})
    messages = []
    while True:
        message = await socket.receive_json(timeout=5)
        if message.get("response_id") == "barrier":
            assert message["response_success"] is True
            return messages
        messages.append(message)


def state_event(namespace="default", entity="light.kitchen"):
    return {
        "namespace": namespace,
        "event_type": "state_changed",
        "data": {"entity_id": entity, "old_state": {"state": "off"}, "new_state": {"state": "on"}},
    }


def assert_notifications(messages, event, expected):
    assert len(messages) == len(expected)
    assert {(message["response_id"], message["response_type"]) for message in messages} == expected
    assert all(message["data"] == event for message in messages)
    assert all(set(message) == {"data", "response_id", "response_type"} for message in messages)


async def test_subscription_without_request_id_keeps_null_correlation():
    async with stream_server() as (client, stream), client.ws_connect("/stream") as socket:
        await socket.send_json(
            {
                "request_type": "listen_event",
                "data": {"handle": "subscription", "namespace": "default", "event": "example"},
            }
        )
        response = await socket.receive_json(timeout=5)
        assert response["response_success"] is True
        assert response["data"] == "subscription"
        assert "response_id" not in response

        event = {"namespace": "default", "event_type": "example", "data": {}}
        await dispatch(stream, event)
        assert_notifications(await notifications(socket), event, {(None, "event")})


async def test_reusable_client_correlates_immediate_notifications_and_handles():
    async with stream_server() as (http, stream), StreamClient(str(http.make_url("/"))) as client:
        handler = next(iter(stream.handlers.values()))
        original = handler._response_success
        event = {"namespace": "default", "event_type": "example", "data": {}}

        async def respond_then_notify(message, data=None):
            await original(message, data)
            if message["request_type"] == "listen_event":
                await handler._event(event)

        handler._response_success = respond_then_notify
        responses = await asyncio.gather(
            client.request_with_id("listen_event", {"namespace": "default", "event": "example", "handle": "one"}),
            client.request_with_id("listen_event", {"namespace": "default", "event": "example", "handle": "two"}),
        )
        assert {response.data for response in responses} == {"one", "two"}
        assert len({response.request_id for response in responses}) == 2
        events = [await client.next_event() for _ in range(3)]
        assert {event["response_id"] for event in events} == {response.request_id for response in responses}
        for response in responses:
            assert await client.request("cancel_listen_event", {"handle": response.data}) is True


async def test_overlapping_state_subscriptions_and_cancellation():
    async with stream_server() as (client, stream), client.ws_connect("/stream") as socket:
        for handle, namespace, entity in [
            ("all", "default", "*"),
            ("exact", "default", "light.kitchen"),
            ("identical", "default", "light.kitchen"),
            ("prefix", "default", "light.*"),
            ("namespace-prefix", "def*", "light.kitchen"),
            ("namespace-all", "*", "light.kitchen"),
            ("wrong-namespace", "other", "*"),
            ("wrong-entity", "default", "sensor.*"),
        ]:
            await subscribe(socket, "state", handle, namespace, entity)

        event = state_event()
        await dispatch(stream, event)
        matching = {"all", "exact", "identical", "prefix", "namespace-prefix", "namespace-all"}
        assert_notifications(await notifications(socket), event, {(f"request-{handle}", "state_changed") for handle in matching})

        assert await request(socket, "cancel_listen_state", "cancel", {"handle": "exact"}) is True
        await dispatch(stream, event)
        matching.remove("exact")
        assert_notifications(await notifications(socket), event, {(f"request-{handle}", "state_changed") for handle in matching})

        await dispatch(stream, state_event("other", "light.kitchen"))
        assert_notifications(
            await notifications(socket),
            state_event("other", "light.kitchen"),
            {("request-wrong-namespace", "state_changed"), ("request-namespace-all", "state_changed")},
        )
        await dispatch(stream, state_event("unmatched", "sensor.x"))
        assert await notifications(socket) == []


async def test_overlapping_event_subscriptions_exclude_state_changes():
    async with stream_server() as (client, stream), client.ws_connect("/stream") as socket:
        for handle, namespace, pattern in [
            ("event-all", "default", "*"),
            ("event-exact", "default", "light_changed"),
            ("event-identical", "default", "light_changed"),
            ("event-prefix", "def*", "light_*"),
            ("event-wrong", "other", "*"),
            ("state-event", "*", "state_changed"),
        ]:
            await subscribe(socket, "event", handle, namespace, pattern)
        await subscribe(socket, "state", "state", "default", "light.*")

        event = {"namespace": "default", "event_type": "light_changed", "data": {"value": 1}}
        await dispatch(stream, event)
        assert_notifications(
            await notifications(socket),
            event,
            {(f"request-{handle}", "event") for handle in ("event-all", "event-exact", "event-identical", "event-prefix")},
        )

        event = state_event()
        await dispatch(stream, event)
        assert_notifications(
            await notifications(socket),
            event,
            {("request-state", "state_changed")},
        )
        assert await request(socket, "cancel_listen_state", "cancel-state", {"handle": "state"}) is True
        await dispatch(stream, state_event())
        assert await notifications(socket) == []

        assert await request(socket, "cancel_listen_event", "cancel", {"handle": "event-all"}) is True
        event = {"namespace": "default", "event_type": "light_changed", "data": {"value": 1}}
        await dispatch(stream, event)
        assert_notifications(
            await notifications(socket),
            event,
            {(f"request-{handle}", "event") for handle in ("event-exact", "event-identical", "event-prefix")},
        )


@pytest.mark.parametrize("kind", ["state", "event"])
async def test_cancel_and_reregister_during_dispatch(kind):
    async with stream_server() as (client, stream), client.ws_connect("/stream") as socket:
        await subscribe(socket, kind, "first", "default", "*")
        await subscribe(socket, kind, "second", "default", "*")
        handler = next(iter(stream.handlers.values()))
        original_respond = handler._respond
        started = asyncio.Event()
        release = asyncio.Event()

        async def pause_first(response):
            if response.get("response_id") == "request-first":
                started.set()
                await release.wait()
            await original_respond(response)

        handler._respond = pause_first
        event = state_event() if kind == "state" else {"namespace": "default", "event_type": "example", "data": {}}
        response_type = "state_changed" if kind == "state" else "event"
        delivery = asyncio.create_task(handler._event(event))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert await request(socket, f"cancel_listen_{kind}", "cancel", {"handle": "second"}) is True
            await subscribe(socket, kind, "second", "default", "*")
        finally:
            release.set()
            await delivery
        assert_notifications(await notifications(socket), event, {("request-first", response_type)})

        await dispatch(stream, event)
        assert_notifications(
            await notifications(socket),
            event,
            {("request-first", response_type), ("request-second", response_type)},
        )


async def test_disconnect_during_dispatch_stops_remaining_deliveries():
    async with stream_server() as (client, stream), client.ws_connect("/stream") as socket:
        await subscribe(socket, "state", "first", "default", "*")
        await subscribe(socket, "state", "second", "default", "*")
        await subscribe(socket, "event", "event", "default", "*")
        handler = next(iter(stream.handlers.values()))
        original_respond = handler._respond
        on_disconnect = stream.on_disconnect
        started = asyncio.Event()
        release = asyncio.Event()
        disconnected = asyncio.Event()
        attempted = []

        async def pause_first(response):
            attempted.append(response["response_id"])
            if response["response_id"] == "request-first":
                started.set()
                await release.wait()
            await original_respond(response)

        async def record_disconnect(handle):
            await on_disconnect(handle)
            disconnected.set()

        handler._respond = pause_first
        stream.on_disconnect = record_disconnect
        delivery = asyncio.create_task(handler._event(state_event()))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await socket.close()
            await asyncio.wait_for(disconnected.wait(), timeout=5)
            assert not stream.handlers
            assert handler.subscriptions == {"state": {}, "event": {}}
        finally:
            release.set()
            await delivery
        assert attempted == ["request-first"]


async def test_connections_are_isolated_and_disconnect_is_cleaned_up():
    async with stream_server() as (client, stream), client.ws_connect("/stream") as first, client.ws_connect("/stream") as second:
        await subscribe(first, "event", "first", "default", "example")
        await subscribe(second, "event", "second", "default", "example")
        first_handler, second_handler = stream.handlers.values()
        event = {"namespace": "default", "event_type": "example", "data": {}}
        await dispatch(stream, event)
        assert_notifications(await notifications(first), event, {("request-first", "event")})
        assert_notifications(await notifications(second), event, {("request-second", "event")})

        with patch.object(first_handler.stream.ws, "send_json", side_effect=ConnectionResetError):
            await dispatch(stream, event)
        assert_notifications(await notifications(second), event, {("request-second", "event")})

        disconnected = asyncio.Event()
        on_disconnect = stream.on_disconnect

        async def record_disconnect(handle):
            await on_disconnect(handle)
            disconnected.set()

        stream.on_disconnect = record_disconnect
        await first.close()
        await asyncio.wait_for(disconnected.wait(), timeout=5)
        assert list(stream.handlers.values()) == [second_handler]
        await dispatch(stream, event)
        assert_notifications(await notifications(second), event, {("request-second", "event")})
