import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.models.config.plugin import MQTTConfig
from appdaemon.models.internal.app_management import UpdateMode
from appdaemon.plugin_management import PluginLifecycleOperation, PluginManagement
from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
    pytest.mark.asyncio,
]


async def test_administrative_stop_drains_real_paho_transport_thread():
    transport_closed = asyncio.Event()

    async def broker(reader, writer):
        try:
            assert await reader.readexactly(1) == b"\x10"
            length = 0
            multiplier = 1
            while True:
                digit = (await reader.readexactly(1))[0]
                length += (digit & 127) * multiplier
                if digit < 128:
                    break
                multiplier *= 128
            await reader.readexactly(length)
            writer.write(b"\x20\x02\x00\x00")
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            transport_closed.set()

    server = await asyncio.start_server(broker, "127.0.0.1", 0)
    async with server:
        ad = MagicMock(loop=asyncio.get_running_loop())
        config = MQTTConfig(
            name="MQTT",
            type="mqtt",
            namespace="mqtt",
            client_host="127.0.0.1",
            client_port=server.sockets[0].getsockname()[1],
            client_topics=[],
        )
        plugin = MqttPlugin(ad, "MQTT", config)
        ad.plugins._plugin_entry.return_value = ("mqtt", {"object": plugin})
        plugin.send_ad_event = AsyncMock()
        plugin.mqtt_connect_event = asyncio.Event()
        try:
            async with asyncio.timeout(3):
                await asyncio.to_thread(plugin.start_mqtt_service, False)
                await plugin.mqtt_connect_event.wait()
            assert plugin.mqtt_connected
            transport_thread = plugin.mqtt_client._thread
            assert transport_thread.is_alive()
            plugin.request_administrative_disconnect()
            await asyncio.wait_for(asyncio.to_thread(plugin.stop), timeout=3)
            assert not transport_thread.is_alive()
            assert not plugin.mqtt_connected
            assert not plugin.is_ready
            await asyncio.wait_for(transport_closed.wait(), timeout=1)
        finally:
            await asyncio.to_thread(plugin.mqtt_client.disconnect)
            await asyncio.to_thread(plugin.mqtt_client.loop_stop)


async def test_message_from_paho_thread_wakes_idle_loop():
    received = asyncio.Event()

    plugin = object.__new__(MqttPlugin)
    plugin.AD = MagicMock(loop=asyncio.get_running_loop())
    plugin.logger = MagicMock()
    plugin.update_perf = MagicMock()
    plugin.record_payload = MagicMock()
    plugin.mqtt_wildcards = []
    plugin.mqtt_binary_topics = []
    plugin.config = SimpleNamespace(event_name="MQTT_MESSAGE")

    async def send_ad_event(data):
        received.set()

    plugin.send_ad_event = send_ad_event

    sent_at = []

    def paho_thread():
        time.sleep(0.2)  # let the loop go idle first
        sent_at.append(time.monotonic())
        plugin.mqtt_on_message(None, None, SimpleNamespace(topic="a/b", payload=b"x"))

    threading.Thread(target=paho_thread).start()
    await asyncio.wait_for(received.wait(), timeout=3)

    assert time.monotonic() - sent_at[0] < 0.5
    plugin.update_perf.assert_called_once_with(updates_recv=1, bytes_recv=1)
    plugin.record_payload.assert_called_once_with(received=1)


@pytest.mark.parametrize("force_start", [False, True])
async def test_mqtt_reconnect_notifies_app_management(monkeypatch, force_start):
    plugin = object.__new__(MqttPlugin)
    plugin.AD = MagicMock()
    plugin.AD.loop = asyncio.get_running_loop()
    plugin.AD.create_task.side_effect = lambda coroutine, **kwargs: plugin.AD.loop.create_task(coroutine, name=kwargs.get("name"))
    plugin.AD.stopping = False
    plugin.name = "mqtt"
    plugin.config = SimpleNamespace(
        namespace="mqtt",
        namespaces=[],
        persist_entities=False,
        event_name="MQTT_MESSAGE",
        force_start=force_start,
        client_host="localhost",
        client_port=1883,
    )
    plugin.logger = MagicMock()
    plugin.error = MagicMock()
    plugin.initialized = False
    plugin.first_time = True
    plugin.mqtt_connected = False
    plugin.administrative_disconnect = False
    plugin.ready_event = asyncio.Event()
    plugin.state = {}
    plugin.get_metadata = MagicMock(return_value={})

    manager = plugin.AD.plugins
    manager.AD = plugin.AD
    manager.plugin_objs = {"mqtt": {"active": False, "name": "mqtt", "object": plugin}}
    manager._plugin_entry.return_value = ("mqtt", manager.plugin_objs["mqtt"])
    manager.plugin_meta = {}
    manager._administrative_intent = {"mqtt": "connected"}
    manager._connection_status = {}
    manager._active_plugin_lifecycle_operations = {}
    manager.refresh_update_time = AsyncMock()

    async def notify_stopped(name, namespace):
        await PluginManagement.notify_plugin_stopped(manager, name, namespace)

    manager.notify_plugin_stopped = AsyncMock(side_effect=notify_stopped)
    plugin.AD.events.process_event = AsyncMock()
    plugin.AD.state.set_namespace_state = AsyncMock()
    plugin.AD.state.entity_exists.return_value = True
    plugin.AD.app_management.check_app_updates = AsyncMock()

    async def connect(*args):
        if force_start:
            raise TimeoutError
        plugin.mqtt_connected = True
        plugin.mqtt_connect_event.set()

    monkeypatch.setattr("appdaemon.utils.run_in_executor", connect)
    sleep_count = 0

    async def advance(*args, **kwargs):
        nonlocal sleep_count
        sleep_count += 1
        await asyncio.sleep(0)
        if sleep_count == 1:
            assert manager.plugin_objs["mqtt"]["active"] is True
            plugin.AD.app_management.check_app_updates.assert_not_awaited()
            plugin.mqtt_on_disconnect(None, None, 1)
        elif sleep_count == 2:
            assert manager.plugin_objs["mqtt"]["active"] is False
            plugin.mqtt_connected = True
        else:
            plugin.AD.stopping = True

    plugin.AD.utility.sleep = AsyncMock(side_effect=advance)
    await plugin.get_updates()
    await asyncio.sleep(0)

    assert [
        call.kwargs["mode"] for call in plugin.AD.app_management.check_app_updates.await_args_list
    ] == [UpdateMode.PLUGIN_FAILED, UpdateMode.PLUGIN_RESTART]
    assert all(
        call.kwargs["plugin_ns"] == "mqtt" for call in plugin.AD.app_management.check_app_updates.await_args_list
    )
    assert manager.plugin_objs["mqtt"]["active"] is True


@pytest.mark.parametrize("requested", ["restart", "reconnect"])
async def test_mqtt_force_start_does_not_report_administrative_recovery_connected(monkeypatch, requested):
    plugin = object.__new__(MqttPlugin)
    plugin.AD = MagicMock()
    plugin.AD.loop = asyncio.get_running_loop()
    plugin.AD.stopping = False
    plugin.name = "mqtt"
    plugin.config = SimpleNamespace(force_start=True, client_host="broker.invalid", client_port=1883)
    plugin.logger = MagicMock()
    plugin.initialized = False
    plugin.mqtt_connected = False
    plugin.administrative_disconnect = False
    plugin.ready_event = asyncio.Event()
    plugin.mqtt_client = MagicMock()
    plugin.get_complete_state = AsyncMock(return_value={})
    plugin.get_metadata = MagicMock(return_value={})
    plugin.notify_plugin_started = AsyncMock()
    operation = PluginLifecycleOperation("mqtt", requested, "generation", status="running")
    plugin.AD.plugins._active_plugin_lifecycle_operations = {"mqtt": operation}

    async def timeout(*_args):
        raise TimeoutError

    async def stop_after_retry(*_args, **_kwargs):
        plugin.AD.stopping = True

    monkeypatch.setattr("appdaemon.utils.run_in_executor", timeout)
    plugin.AD.utility.sleep = AsyncMock(side_effect=stop_after_retry)
    await plugin.get_updates()

    plugin.notify_plugin_started.assert_not_awaited()
    assert not plugin.mqtt_connected
    assert not plugin.ready_event.is_set()
    assert operation.status == "running"
    plugin.mqtt_client.loop_stop.assert_called_once()
