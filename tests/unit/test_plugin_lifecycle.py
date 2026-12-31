import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.adapi import ADAPI
from appdaemon.models.config.app import AppConfig
from appdaemon.models.config.plugin import MQTTConfig
from appdaemon.plugin_management import PluginBase, PluginLifecycleOperation, PluginManagement
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin
from appdaemon.runtime_dependencies import RuntimeDependencyObserver
from appdaemon.services import Services

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def runtime_ad():
    ad = MagicMock()
    ad.stopping = False
    ad.in_shutdown_cleanup = False
    ad.create_task.side_effect = lambda coroutine, **kwargs: ad.loop.create_task(
        coroutine, name=kwargs.get("name")
    )
    ad.own_task.side_effect = lambda task: task
    return ad


@pytest.mark.asyncio
async def test_replacement_runtime_hass_dispatch_and_retired_cleanup_are_isolated():
    previous, current = runtime_ad(), runtime_ad()
    for ad in (previous, current):
        ad.services = Services(ad)
        plugin = object.__new__(HassPlugin)
        plugin.AD = ad
        plugin.config = SimpleNamespace(namespace="runtime-isolation")
        plugin.logger = MagicMock()
        plugin.services = {}
        plugin.connect_event = asyncio.Event()
        plugin.connect_event.set()
        plugin.ready_event = asyncio.Event()
        plugin.ready_event.set()
        plugin.websocket_send_json = AsyncMock(return_value={"success": True})
        ad.plugins.get_plugin_object.return_value = plugin
        await plugin.check_register_service("light", "turn_on", silent=True)

    old_plugin = previous.plugins.get_plugin_object()
    new_plugin = current.plugins.get_plugin_object()
    old_plugin.connect_event.clear()
    result = await current.services.call_service("runtime-isolation", "light", "turn_on", {"phase": "replacement"}, raise_errors=True)
    assert result == {"success": True}
    new_plugin.websocket_send_json.assert_awaited_once()
    old_plugin.websocket_send_json.assert_not_awaited()

    previous.services.clear_plugin_services(old_plugin)
    assert await current.services.call_service("runtime-isolation", "light", "turn_on", {"phase": "after_cleanup"}, raise_errors=True) == {"success": True}
    assert new_plugin.websocket_send_json.await_count == 2


@pytest.mark.asyncio
async def test_app_service_payload_excludes_internal_ownership_for_hass_and_app():
    ad = runtime_ad()
    ad.services = Services(ad)
    ad.services.services = {}
    ad.services.services_lock = threading.RLock()
    ad.plugins.get_plugin_from_namespace.return_value = None
    app_config = AppConfig.model_validate({"name": "caller", "module": "example", "class": "Example"})
    ad.app_management.app_config.root = {"caller": app_config}
    ad.app_management.objects = {"caller": SimpleNamespace(id="generation", retiring=False)}
    ad.app_management.runtime_dependencies = RuntimeDependencyObserver()
    api = object.__new__(ADAPI)
    api.AD = ad
    api.config_model = app_config
    api._managed_id = "generation"
    api.namespace = "default"
    api.logger = MagicMock()
    api._check_entity = MagicMock()

    hass = object.__new__(HassPlugin)
    hass.config = SimpleNamespace(namespace="default")
    hass.namespace = "default"
    hass.services = {}
    hass.connect_event = MagicMock()
    hass.connect_event.is_set.return_value = True
    hass.websocket_send_json = AsyncMock(return_value={"success": True})
    ad.services.register_service("default", "climate", "set_temperature", hass.call_plugin_service, silent=True)
    app_callback = AsyncMock()

    async def app_service(namespace, domain, service, data):
        return await app_callback(namespace, domain, service, data)

    ad.services.register_service("default", "example", "service", app_service, silent=True, name="provider")

    await ADAPI.call_service.__wrapped__(api, "climate/set_temperature", entity_id="climate.test", temperature=72)
    assert hass.websocket_send_json.await_args.kwargs["service_data"] == {"temperature": 72}
    await ADAPI.call_service.__wrapped__(api, "example/service", value=42)
    assert app_callback.await_args.args == ("default", "example", "service", {"value": 42})


@pytest.mark.asyncio
async def test_app_mqtt_subscription_receives_generation_without_polluting_data(monkeypatch):
    ad = runtime_ad()
    ad.loop = asyncio.get_running_loop()
    ad.events.process_event = AsyncMock()
    ad.services = Services(ad)
    ad.services.services = {}
    ad.services.services_lock = threading.RLock()
    ad.plugins.get_plugin_from_namespace.return_value = None
    app_config = AppConfig.model_validate({"name": "caller", "module": "example", "class": "Example"})
    ad.app_management.app_config.root = {"caller": app_config}
    ad.app_management.objects = {"caller": SimpleNamespace(id="generation", retiring=False)}
    ad.app_management.runtime_dependencies = RuntimeDependencyObserver()
    api = object.__new__(ADAPI)
    api.AD = ad
    api.config_model = app_config
    api._managed_id = "generation"
    api.namespace = "mqtt"
    api.logger = MagicMock()

    mqtt = object.__new__(MqttPlugin)
    mqtt.AD = ad
    mqtt.name = "MQTT"
    mqtt.logger = MagicMock()
    mqtt.generation = "plugin-generation"
    mqtt.mqtt_connected = True
    mqtt.config = SimpleNamespace(
        namespace="mqtt",
        client_topics=[],
        client_qos=0,
        birth_topic="birth",
        birth_payload="online",
        birth_retain=False,
        client_host="broker.invalid",
        client_port=1883,
        event_name="MQTT_MESSAGE",
    )
    mqtt.mqtt_client = MagicMock()
    mqtt.mqtt_client.publish.return_value = (0, 1)
    mqtt.record_payload = MagicMock()
    mqtt.subscription_owners = {}
    mqtt.mqtt_connect_event = MagicMock()
    mqtt.send_ad_event = AsyncMock()
    mqtt.mqtt_subscribe = MagicMock(return_value=(0, 1))
    mqtt.mqtt_on_connect(mqtt.mqtt_client, None, None, 0)
    assert "subscribe" in ad.services.services["mqtt"]["mqtt"]

    async def execute(_self, fn, *args):
        return fn(*args)

    monkeypatch.setattr("appdaemon.plugins.mqtt.mqttplugin.utils.run_in_executor", execute)
    await ADAPI.call_service.__wrapped__(api, "mqtt/subscribe", topic="shared/topic")
    mqtt.mqtt_subscribe.assert_called_once_with("shared/topic", 0, ("app", "caller:generation"))
    await asyncio.sleep(0)


class LifecyclePlugin(PluginBase):
    async def get_updates(self):
        await self._administrative_reconnect_event.wait()

    async def get_complete_state(self):
        return {}

    async def administrative_disconnect_transport(self):
        self.ready_event.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [True, False])
@pytest.mark.parametrize("connection_lost", [False, True])
async def test_plugin_operation_waits_for_application_restoration(restored, connection_lost):
    ad = runtime_ad()
    ad.loop = asyncio.get_running_loop()
    ad.stopping = False
    ad.apps_enabled = True
    ad.events.process_event = AsyncMock()
    ad.state.set_namespace_state = AsyncMock()
    ad.state.entity_exists.return_value = True
    scan_entered = asyncio.Event()
    scan_release = asyncio.Event()

    async def scan(**_kwargs):
        scan_entered.set()
        await scan_release.wait()

    app_config = AppConfig.model_validate({"name": "affected", "module": "example", "class": "Example"})
    ad.app_management = SimpleNamespace(
        check_app_updates=scan,
        stopped_plugin_apps={"default": {"affected"}, "HASS": {"affected"}},
        app_config=SimpleNamespace(root={"affected": app_config}),
        manually_stopped_apps=set(),
        _app_starts_in_progress=set(),
        objects={},
        is_app_running=lambda _name: restored,
        get_state=AsyncMock(return_value="idle" if restored else "initialize_error"),
    )
    manager = object.__new__(PluginManagement)
    manager.AD = ad
    manager.plugin_objs = {}
    manager.plugin_meta = {}
    manager.last_plugin_state = {}
    manager._administrative_intent = {"HASS": "connected"}
    manager._connection_status = {}
    manager._plugin_lifecycle_operations = __import__("collections").deque(maxlen=256)
    manager._active_plugin_lifecycle_operations = {}
    manager._plugin_lifecycle_locks = {}
    manager.refresh_update_time = AsyncMock()
    manager.process_meta = MagicMock()
    manager.logger = MagicMock()
    ad.plugins = manager
    plugin = LifecyclePlugin(ad, "HASS", SimpleNamespace(namespace="default", namespaces=[], persist_entities=False))
    plugin.first_time = False
    plugin.ready_event.set()
    manager._register_plugin("HASS", plugin, "default")
    operation = PluginLifecycleOperation("HASS", "reconnect", plugin.generation, status="running")
    manager._plugin_lifecycle_operations.append(operation)
    manager._active_plugin_lifecycle_operations["HASS"] = operation

    await plugin.notify_plugin_started({}, {})
    await asyncio.wait_for(scan_entered.wait(), 2)
    assert operation.status == "running"
    conflict = await manager.submit_plugin_lifecycle("HASS", "disconnect", generation=plugin.generation)
    assert conflict.status == "conflict"
    assert conflict.diagnostic == "PluginLifecycleInProgress"
    for _ in range(256):
        conflict = await manager.submit_plugin_lifecycle("HASS", "disconnect", generation=plugin.generation)
        assert conflict.status == "conflict"
    assert manager.get_plugin_lifecycle_operation(operation.id) is operation
    if connection_lost:
        manager.plugin_objs["default"]["active"] = False
        plugin.ready_event.clear()
    scan_release.set()
    async with asyncio.timeout(2):
        while operation.status == "running":
            await asyncio.sleep(0)
    assert operation.status == ("blocked" if connection_lost else "succeeded" if restored else "partial")
    if connection_lost:
        assert operation.diagnostic == "PluginConnectionLost"
    assert operation.effects == [{"app": "affected", "status": "succeeded" if restored else "failed"}]
    assert manager.get_plugin_lifecycle_operation(operation.id) is operation


def test_plugin_dependency_config_is_bounded_and_explicit():
    app = AppConfig.model_validate({
        "name": "example",
        "module": "example",
        "class": "Example",
        "plugin_dependencies": ["HASS", "MQTT"],
    })
    assert app.plugin_dependencies == {"HASS", "MQTT"}


def test_runtime_dependency_observer_is_bounded():
    observer = RuntimeDependencyObserver()
    for index in range(observer.MAX_RELATIONS + 20):
        observer.record_plugin_relationship(
            f"app-{index}",
            f"generation-{index}",
            "config",
            "HASS",
            provenance="get_plugin_api",
        )
    assert len(observer._relationships) == observer.MAX_RELATIONS


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_administrative_disconnect_reconnect_lifecycle():
    ad = runtime_ad()
    ad.loop = asyncio.get_running_loop()
    ad.app_management = SimpleNamespace(
        runtime_dependencies=RuntimeDependencyObserver(),
        stop_plugin_affected_apps=AsyncMock(return_value=(True, [])),
        add_plugin_object=MagicMock(),
        check_app_updates=AsyncMock(),
    )
    ad.events = SimpleNamespace(process_event=AsyncMock())
    ad.plugins = None
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.get_error.return_value = MagicMock()
    ad.logging.get_diag.return_value = MagicMock()
    ad.apps_enabled = True

    manager = object.__new__(PluginManagement)
    manager.AD = ad
    manager.config = {}
    manager.plugin_meta = {}
    manager.plugin_objs = {}
    manager.last_plugin_state = {}
    manager._plugin_lifecycle_locks = {}
    manager._plugin_lifecycle_operations = __import__("collections").deque(maxlen=256)
    manager._active_plugin_lifecycle_operations = {}
    manager._plugin_tasks = {}
    manager._administrative_intent = {}
    manager._connection_status = {}
    manager.logger = MagicMock()
    manager.error = MagicMock()

    cfg = SimpleNamespace(
        namespace="hass",
        namespaces=[],
        plugin_module="appdaemon.plugins.hass.hassplugin",
        plugin_class="HassPlugin",
        _lifecycle_revision="a" * 32,
    )
    plugin = LifecyclePlugin(ad, "HASS", cfg)
    manager._register_plugin("HASS", plugin, "hass")
    task = asyncio.create_task(plugin.get_updates())
    manager._plugin_tasks["HASS"] = task

    disconnected = await manager.submit_plugin_lifecycle(
        "HASS",
        "disconnect",
        generation=plugin.generation,
    )
    await asyncio.sleep(0)
    assert disconnected.status == "succeeded"
    assert manager.get_plugin_status("HASS")["intent"] == "disconnected"

    reconnected = await manager.submit_plugin_lifecycle(
        "HASS",
        "reconnect",
        generation=plugin.generation,
    )
    await asyncio.sleep(0)
    assert reconnected.status == "running"
    assert manager.get_plugin_status("HASS")["intent"] == "connected"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_mqtt_subscription_owners_survive_shared_generation():
    plugin = object.__new__(MqttPlugin)
    plugin.generation = "plugin-generation"
    plugin.name = "MQTT"
    plugin.logger = MagicMock()
    plugin.mqtt_lock = __import__("threading").Lock()
    plugin.config = SimpleNamespace(
        client_topics=["configured/topic"],
        client_qos=0,
        client_host="broker.invalid",
        client_port=1883,
        shutdown_payload=None,
        will_topic=None,
    )
    plugin.subscription_owners = {
        "configured/topic": {("plugin", "plugin-generation")},
        "shared/topic": {
            ("app", "app-a:generation-a"),
            ("app", "app-b:generation-b"),
        },
    }
    plugin.mqtt_wildcards = []
    plugin.mqtt_binary_topics = []
    plugin.mqtt_connected = True
    plugin.mqtt_client = MagicMock()
    plugin.mqtt_client.unsubscribe = MagicMock(return_value=(0,))
    plugin.mqtt_client.subscribe = MagicMock(return_value=(0,))
    plugin.update_perf = MagicMock()
    plugin.record_payload = MagicMock()
    plugin.remove_mqtt_wildcard = MagicMock()
    plugin.remove_mqtt_binary = MagicMock()

    plugin.unsubscribe_app_generation("app-a", "generation-a")
    assert plugin.subscription_owners["shared/topic"] == {
        ("app", "app-b:generation-b"),
    }
    plugin.mqtt_client.unsubscribe.assert_not_called()

    plugin.unsubscribe_app_generation("app-b", "generation-b")
    assert "shared/topic" not in plugin.subscription_owners
    plugin.mqtt_client.unsubscribe.assert_called_once_with("shared/topic")
    plugin.mqtt_subscribe("transient/topic", 0, ("app", "app-a:generation-a"))
    assert plugin.config.client_topics == ["configured/topic"]
    plugin.unsubscribe_app_generation("app-a", "generation-a")
    assert "transient/topic" not in plugin.subscription_owners
    assert plugin.config.client_topics == ["configured/topic"]


def test_auxiliary_api_observes_plugin_and_owned_service_generation():
    observer = RuntimeDependencyObserver()
    app_cfg = AppConfig.model_validate({
        "name": "caller",
        "module": "example",
        "class": "Example",
    })
    managed = SimpleNamespace(id="generation-caller", retiring=False)
    ad = SimpleNamespace(
        require_runtime_work=lambda: None,
        app_management=SimpleNamespace(
            runtime_dependencies=observer,
            app_config=SimpleNamespace(root={"caller": app_cfg}),
            objects={"caller": managed},
        ),
        plugins=SimpleNamespace(
            get_plugin_from_namespace=lambda namespace: "HASS" if namespace == "hass" else "MQTT",
        ),
        services=SimpleNamespace(
            get_service_owner=lambda namespace, domain, service: (
                ("provider", "generation-provider")
                if (namespace, domain, service) == ("hass", "notify", "send")
                else None
            ),
        ),
    )
    api = object.__new__(ADAPI)
    api.AD = ad
    api._managed_id = "generation-caller"
    api.config_model = app_cfg
    api._observe_plugin_namespace("hass")
    api._observe_app_or_plugin_service("hass", "notify", "send")

    relationships = observer.app_plugin_relationships("caller")
    assert {item.target for item in relationships} == {"HASS"}
    assert {item.target for item in observer.app_relationships("caller")} == {"provider"}
    managed.id = "replacement-generation"
    with pytest.raises(RuntimeError, match="no longer active"):
        api._observe_plugin_namespace("mqtt")
    with pytest.raises(RuntimeError, match="no longer active"):
        api._observe_app_or_plugin_service("mqtt", "notify", "send")
    assert {item.target for item in observer.app_plugin_relationships("caller")} == {"HASS"}


@pytest.mark.asyncio
async def test_mqtt_restart_replaces_instance_and_rebuilds_subscriptions(monkeypatch):
    ad = runtime_ad()
    ad.loop = asyncio.get_running_loop()
    ad.services = Services(ad)
    ad.services.services = {}
    ad.services.services_lock = threading.RLock()
    ad.apps_enabled = True
    ad.stopping = False
    ad.app_management = SimpleNamespace(
        runtime_dependencies=RuntimeDependencyObserver(),
        stop_plugin_affected_apps=AsyncMock(return_value=(True, ["app-a"])),
        add_plugin_object=MagicMock(),
        check_app_updates=AsyncMock(),
        stopped_plugin_apps={},
    )
    ad.events = SimpleNamespace(process_event=AsyncMock())
    ad.state = SimpleNamespace(
        set_namespace_state=AsyncMock(),
        entity_exists=MagicMock(return_value=True),
    )
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.get_error.return_value = MagicMock()

    manager = object.__new__(PluginManagement)
    manager.AD = ad
    ad.plugins = manager
    manager.plugin_meta = {}
    manager.plugin_objs = {}
    manager.last_plugin_state = {}
    manager._plugin_lifecycle_locks = {}
    manager._plugin_lifecycle_operations = __import__("collections").deque(maxlen=256)
    manager._active_plugin_lifecycle_operations = {}
    manager._plugin_tasks = {}
    manager._administrative_intent = {}
    manager._connection_status = {}
    manager.logger = MagicMock()
    manager.error = MagicMock()
    manager.config = {}
    manager.refresh_update_time = AsyncMock()
    manager.process_meta = MagicMock()

    cfg = MQTTConfig.model_validate({
        "name": "MQTT",
        "type": "mqtt",
        "namespace": "mqtt",
        "client_host": "broker.invalid",
        "client_topics": ["configured/topic"],
        "birth_topic": "birth/topic",
        "shutdown_payload": "offline",
        "will_topic": "will/topic",
    })
    manager.config = {"MQTT": cfg}

    class FakeMqttClient:
        def __init__(self, *args, **kwargs):
            self.subscriptions = []
            self.unsubscriptions = []
            self.disconnect_calls = 0
            self.loop_stop_calls = 0
            self.published = []

        def subscribe(self, topic, qos):
            self.subscriptions.append((topic, qos))
            return (0,)

        def unsubscribe(self, topic):
            self.unsubscriptions.append(topic)
            return (0,)

        def publish(self, topic, payload, qos, retain):
            self.published.append((topic, payload, qos, retain))
            return (0,)

        def disconnect(self):
            self.disconnect_calls += 1

        def loop_stop(self):
            self.loop_stop_calls += 1

        def loop_start(self):
            return None

        def is_connected(self):
            return True

    old_client = FakeMqttClient()
    replacement_client = FakeMqttClient()
    clients = iter([old_client, replacement_client])
    monkeypatch.setattr("appdaemon.plugins.mqtt.mqttplugin.mqtt.Client", lambda *args, **kwargs: next(clients))

    old = MqttPlugin(ad, "MQTT", cfg)
    old.mqtt_connected = True
    old.ready_event.set()
    old.subscription_owners = {
        "configured/topic": {("plugin", old.generation)},
        "plugin/runtime": {("plugin", old.generation)},
        "shared/topic": {
            ("app", "app-a:generation-a"),
            ("app", "app-b:generation-b"),
        },
    }
    manager._register_plugin("MQTT", old, "mqtt")
    for service in ("subscribe", "unsubscribe", "publish"):
        ad.services.register_service("mqtt", "mqtt", service, old.call_plugin_service, app_owner_aware=True)

    old_task = asyncio.create_task(asyncio.Event().wait())
    manager._plugin_tasks["MQTT"] = old_task

    async def replacement_updates(self):
        self.mqtt_connect_event = MagicMock()
        self.mqtt_on_connect(self.mqtt_client, None, None, 0)
        self.ready_event.set()
        await self.notify_plugin_started(
            {},
            {"sensor.test": {"state": "on", "attributes": {}}},
        )
        await asyncio.Event().wait()

    monkeypatch.setattr(MqttPlugin, "get_updates", replacement_updates)

    async def execute(_self, fn, *args):
        return fn(*args)

    monkeypatch.setattr("appdaemon.plugins.mqtt.mqttplugin.utils.run_in_executor", execute)
    operation = await manager.submit_plugin_lifecycle(
        "MQTT",
        "restart",
        generation=old.generation,
    )
    await asyncio.sleep(0.01)

    replacement = manager._plugin_entry("MQTT")[1]["object"]
    assert replacement is not old
    assert replacement.generation != old.generation
    assert old_task.done() and old_task.cancelled()
    assert old_client.loop_stop_calls == 1
    assert old_client.disconnect_calls == 1
    assert cfg.client_topics == ["configured/topic"]

    stale_calls = len(replacement_client.published)
    old.mqtt_on_message(None, None, SimpleNamespace(topic="shared/topic", payload=b"stale"))
    old.mqtt_on_connect(None, None, None, 0)
    assert len(replacement_client.published) == stale_calls

    assert replacement.subscription_owners["configured/topic"] == {
        ("plugin", replacement.generation),
    }
    assert replacement.subscription_owners["plugin/runtime"] == {
        ("plugin", replacement.generation),
    }
    assert replacement.subscription_owners["shared/topic"] == {
        ("app", "app-a:generation-a"),
        ("app", "app-b:generation-b"),
    }

    assert ("configured/topic", cfg.client_qos) in replacement_client.subscriptions
    assert ("plugin/runtime", cfg.client_qos) in replacement_client.subscriptions
    assert ("shared/topic", cfg.client_qos) in replacement_client.subscriptions
    for service in ("subscribe", "unsubscribe", "publish"):
        assert ad.services.services["mqtt"]["mqtt"][service]["callback"].__self__ is replacement
    result = await ad.services.call_service("mqtt", "mqtt", "publish", {"topic": "outbound", "payload": "hello"})
    assert result == (0,)
    assert ("outbound", "hello", cfg.client_qos, False) in replacement_client.published

    assert operation.status == "succeeded"
    assert operation.result_generation == replacement.generation

    replacement_task = manager._plugin_tasks["MQTT"]
    replacement_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await replacement_task


@pytest.mark.asyncio
async def test_hass_restart_creates_fresh_instance(monkeypatch):
    ad = runtime_ad()
    ad.loop = asyncio.get_running_loop()
    ad.apps_enabled = True
    ad.app_management = SimpleNamespace(
        runtime_dependencies=RuntimeDependencyObserver(),
        stop_plugin_affected_apps=AsyncMock(return_value=(True, [])),
        add_plugin_object=MagicMock(),
        check_app_updates=AsyncMock(),
    )
    ad.events = SimpleNamespace(process_event=AsyncMock())
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.get_error.return_value = MagicMock()

    manager = object.__new__(PluginManagement)
    manager.AD = ad
    manager.plugin_meta = {}
    manager.plugin_objs = {}
    manager.last_plugin_state = {}
    manager._plugin_lifecycle_locks = {}
    manager._plugin_lifecycle_operations = __import__("collections").deque(maxlen=256)
    manager._active_plugin_lifecycle_operations = {}
    manager._plugin_tasks = {}
    manager._administrative_intent = {}
    manager._connection_status = {}
    manager.logger = MagicMock()
    manager.error = MagicMock()

    cfg = SimpleNamespace(
        name="HASS",
        namespace="hass",
        namespaces=[],
        plugin_module="appdaemon.plugins.hass.hassplugin",
        plugin_class="HassPlugin",
        _lifecycle_revision="h" * 32,
    )
    manager.config = {"HASS": cfg}
    old = HassPlugin(ad, "HASS", cfg)
    old.logger = MagicMock()
    old.ws = SimpleNamespace(close=AsyncMock())
    old.session = SimpleNamespace(close=AsyncMock())
    old.ready_event.set()
    manager._register_plugin("HASS", old, "hass")

    monkeypatch.setattr(HassPlugin, "get_updates", AsyncMock())
    old_task = asyncio.create_task(asyncio.sleep(0))
    await old_task
    manager._plugin_tasks["HASS"] = old_task

    operation = await manager.submit_plugin_lifecycle(
        "HASS",
        "restart",
        generation=old.generation,
    )
    await asyncio.sleep(0.01)

    replacement = manager._plugin_entry("HASS")[1]["object"]
    assert replacement is not old
    assert replacement.generation != old.generation
    assert manager.get_plugin_generation("HASS") == replacement.generation
    assert operation.status == "running"


@pytest.mark.asyncio
async def test_hass_and_mqtt_disconnected_transports_do_not_reconnect():
    ad = runtime_ad()
    ad.loop = asyncio.get_running_loop()
    ad.app_management = SimpleNamespace(
        runtime_dependencies=RuntimeDependencyObserver(),
        stop_plugin_affected_apps=AsyncMock(return_value=(True, [])),
        add_plugin_object=MagicMock(),
        check_app_updates=AsyncMock(),
    )
    ad.events = SimpleNamespace(process_event=AsyncMock())
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.get_error.return_value = MagicMock()

    manager = object.__new__(PluginManagement)
    manager.AD = ad
    manager.config = {}
    manager.plugin_meta = {}
    manager.plugin_objs = {}
    manager.last_plugin_state = {}
    manager._plugin_lifecycle_locks = {}
    manager._plugin_lifecycle_operations = __import__("collections").deque(maxlen=256)
    manager._active_plugin_lifecycle_operations = {}
    manager._plugin_tasks = {}
    manager._administrative_intent = {}
    manager._connection_status = {}
    manager.logger = MagicMock()
    manager.error = MagicMock()

    hass_cfg = SimpleNamespace(
        namespace="hass",
        namespaces=[],
        plugin_module="appdaemon.plugins.hass.hassplugin",
        plugin_class="HassPlugin",
        _lifecycle_revision="h" * 32,
    )
    hass = object.__new__(HassPlugin)
    hass.AD = ad
    hass.name = "HASS"
    hass.config = hass_cfg
    hass.generation = "hass-generation"
    hass.logger = MagicMock()
    hass.connection_epoch = 0
    hass.administrative_disconnect = False
    hass._administrative_reconnect_event = asyncio.Event()
    hass.ready_event = asyncio.Event()
    hass.ready_event.set()
    hass.connect_event = asyncio.Event()
    hass_ws_close = AsyncMock()
    hass_session_close = AsyncMock()
    hass.ws = SimpleNamespace(close=hass_ws_close)
    hass.session = SimpleNamespace(close=hass_session_close)
    hass.get_updates = AsyncMock()
    manager._register_plugin("HASS", hass, "hass")

    disconnected = await manager.submit_plugin_lifecycle(
        "HASS",
        "disconnect",
        generation=hass.generation,
    )
    await asyncio.sleep(0)
    assert disconnected.status == "succeeded"
    hass_ws_close.assert_awaited_once()
    hass_session_close.assert_awaited_once()
    assert hass.ready_event.is_set() is False
    assert hass.administrative_disconnect is True

    mqtt_cfg = SimpleNamespace(
        namespace="mqtt",
        namespaces=[],
        client_topics=["configured/topic"],
        client_qos=0,
        client_host="broker.invalid",
        client_port=1883,
        will_topic=None,
        birth_topic=None,
        shutdown_payload=None,
        will_payload="offline",
        birth_payload="online",
        birth_retain=False,
        will_retain=False,
        verify_cert=True,
        _lifecycle_revision="m" * 32,
    )
    mqtt = object.__new__(MqttPlugin)
    mqtt.AD = ad
    mqtt.name = "MQTT"
    mqtt.config = mqtt_cfg
    mqtt.generation = "mqtt-generation"
    mqtt.connection_epoch = 0
    mqtt.administrative_disconnect = False
    mqtt._administrative_reconnect_event = asyncio.Event()
    mqtt.ready_event = asyncio.Event()
    mqtt.ready_event.set()
    mqtt.initialized = True
    mqtt.mqtt_connected = True
    mqtt.subscription_owners = {
        "configured/topic": {("plugin", mqtt.generation)},
        "shared/topic": {("app", "app:generation")},
    }
    mqtt.mqtt_wildcards = []
    mqtt.mqtt_binary_topics = []
    mqtt.mqtt_client = MagicMock()
    mqtt.mqtt_client.unsubscribe = MagicMock(return_value=(0,))
    mqtt.mqtt_client.subscribe = MagicMock(return_value=(0,))
    mqtt.mqtt_client.disconnect = MagicMock()
    mqtt.mqtt_client.loop_stop = MagicMock()
    mqtt.mqtt_client.publish = MagicMock(return_value=(0,))
    mqtt.mqtt_lock = __import__("threading").Lock()
    mqtt.logger = MagicMock()
    mqtt.payload_size = MagicMock(return_value=0)
    mqtt.record_payload = MagicMock()
    mqtt.update_perf = MagicMock()
    mqtt.remove_mqtt_wildcard = MagicMock()
    mqtt.remove_mqtt_binary = MagicMock()
    mqtt.administrative_reconnect_transport = AsyncMock()
    mqtt.get_updates = AsyncMock()
    manager._register_plugin("MQTT", mqtt, "mqtt")

    mqtt_disconnected = await manager.submit_plugin_lifecycle(
        "MQTT",
        "disconnect",
        generation=mqtt.generation,
    )
    await asyncio.sleep(0)
    assert mqtt_disconnected.status == "succeeded", mqtt_disconnected.diagnostic
    mqtt.mqtt_client.disconnect.assert_called_once()
    mqtt.mqtt_client.loop_stop.assert_called_once()
    assert mqtt.administrative_disconnect is True
    assert mqtt.subscription_owners == {
        "configured/topic": {("plugin", mqtt.generation)},
        "shared/topic": {("app", "app:generation")},
    }
    assert mqtt_cfg.client_topics == ["configured/topic"]

    mqtt_reconnected = await manager.submit_plugin_lifecycle(
        "MQTT",
        "reconnect",
        generation=mqtt.generation,
    )
    await asyncio.sleep(0)
    mqtt.administrative_reconnect_transport.assert_awaited_once()
    assert mqtt_reconnected.status == "running"
    mqtt.mqtt_connect_event = MagicMock()
    mqtt_cfg.event_name = "MQTT_MESSAGE"
    mqtt.mqtt_on_connect(mqtt.mqtt_client, None, None, 0)
    assert {call.args[0] for call in mqtt.mqtt_client.subscribe.call_args_list} == {
        "configured/topic", "shared/topic",
    }
    assert mqtt_cfg.client_topics == ["configured/topic"]
