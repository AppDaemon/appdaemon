import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.models.internal.app_management import UpdateMode
from appdaemon.plugin_management import PluginManagement
from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
    pytest.mark.asyncio,
]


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
    plugin.ready_event = asyncio.Event()
    plugin.state = {}
    plugin.get_metadata = MagicMock(return_value={})

    manager = plugin.AD.plugins
    manager.AD = plugin.AD
    manager.plugin_objs = {"mqtt": {"active": False}}
    manager.plugin_meta = {}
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
