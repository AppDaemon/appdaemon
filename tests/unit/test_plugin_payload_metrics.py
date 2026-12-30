import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import WSMessage, WSMsgType
from appdaemon.plugin_management import PluginBase, PluginManagement
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


def plugin(cls, name):
    instance = object.__new__(cls)
    ad = MagicMock()
    ad.loop = asyncio.get_running_loop()
    PluginBase.__init__(instance, ad, name, SimpleNamespace(client_qos=0))
    instance._payload_previous = (100.0, 0, 0)
    return instance


async def test_payload_samples_measure_actual_elapsed_time_and_isolate_instances(monkeypatch):
    hass = plugin(HassPlugin, "hass")
    mqtt = plugin(MqttPlugin, "mqtt")
    hass.maintenance_tasks = []
    hass.process_websocket_json = AsyncMock()
    mqtt.update_perf = MagicMock()
    mqtt.mqtt_wildcards = []
    mqtt.mqtt_binary_topics = []
    mqtt.config.event_name = "MQTT_MESSAGE"
    mqtt.send_ad_event = AsyncMock()
    mqtt.mqtt_connected = True
    mqtt.mqtt_client = MagicMock()
    mqtt.mqtt_client.publish.return_value = (0, 1)

    async def execute(_owner, function, *args):
        return function(*args)

    monkeypatch.setattr("appdaemon.plugins.mqtt.mqttplugin.utils.run_in_executor", execute)
    message = '{"value":"é"}'
    await hass.match_ws_msg(WSMessage(WSMsgType.TEXT, message, ""))
    mqtt.mqtt_on_message(None, None, SimpleNamespace(topic="test", payload="é".encode()))
    await mqtt.call_plugin_service("mqtt", "mqtt", "publish", {"topic": "test", "payload": "é"})
    await asyncio.sleep(0)
    for instance in (hass, mqtt):
        instance.sample_payload(104.0, "2030-01-01T00:00:00+00:00", 10)
    assert hass.payload_sample["received_per_second"] == len(message.encode()) / 4
    assert hass.payload_sample["sent_per_second"] == 0
    assert mqtt.payload_sample["received_per_second"] == 0.5
    assert mqtt.payload_sample["sent_per_second"] == 0.5
    mqtt.sample_payload(112.0, "2030-01-01T00:00:08+00:00", 10)
    assert mqtt.payload_sample["received_per_second"] == 0
    assert mqtt.payload_sample["sent_per_second"] == 0


async def test_plugin_manager_samples_each_instance_on_its_existing_cycle(monkeypatch):
    first = plugin(HassPlugin, "first")
    second = plugin(MqttPlugin, "second")
    first.record_payload(sent=20)
    second.record_payload(sent=30)
    manager = object.__new__(PluginManagement)
    manager.perf_count = 9
    manager.plugin_objs = {
        "one": {"object": first},
        "two": {"object": second},
    }
    manager.AD = SimpleNamespace(config=SimpleNamespace(utility_delay=timedelta(seconds=2)))
    monkeypatch.setattr("appdaemon.plugin_management.monotonic", lambda: 105.0)
    await manager.get_plugin_perf_data()
    assert first.payload_sample["sent_per_second"] == 4
    assert second.payload_sample["sent_per_second"] == 6
    assert first.payload_sample["interval_seconds"] == 20


@pytest.mark.parametrize("payload,size", [("é", 2), (b"\x00\xff", 2), (123, 3), (None, 0)])
async def test_mqtt_counts_only_accepted_publish_payloads(monkeypatch, payload, size):
    mqtt = plugin(MqttPlugin, "mqtt")
    mqtt.mqtt_connected = True
    mqtt.mqtt_client = MagicMock()
    mqtt.update_perf = MagicMock()

    async def execute(_owner, function, *args):
        return function(*args)

    monkeypatch.setattr("appdaemon.plugins.mqtt.mqttplugin.utils.run_in_executor", execute)
    mqtt.mqtt_client.publish.return_value = (4, 1)
    await mqtt.call_plugin_service("mqtt", "mqtt", "publish", {"topic": "test", "payload": payload})
    mqtt.sample_payload(104, "2030-01-01T00:00:00+00:00", 10)
    assert mqtt.payload_sample["sent_per_second"] == 0
    mqtt.mqtt_client.publish.return_value = (0, 2)
    await mqtt.call_plugin_service("mqtt", "mqtt", "publish", {"topic": "test", "payload": payload})
    mqtt.sample_payload(108, "2030-01-01T00:00:04+00:00", 10)
    assert mqtt.payload_sample["sent_per_second"] == size / 4
