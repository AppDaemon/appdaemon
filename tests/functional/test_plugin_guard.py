import asyncio
import functools
import os
import uuid
from pathlib import Path
from shutil import copyfile
from time import perf_counter
from types import SimpleNamespace

import pytest
import yaml
from appdaemon.adapi import ADAPI
from appdaemon.exceptions import DependencyNotRunning
from appdaemon.models.config.plugin import HASSConfig, MQTTConfig, PluginConfig
from appdaemon.models.internal.app_management import ManagedObject, UpdateActions, UpdateMode
from appdaemon.plugin_management import PluginBase, PluginLifecycleOperation
from appdaemon.plugins.hass.hassapi import Hass
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "hello_world"
ANOTHER_APP = "another_app"
ORPHAN_APP = "orphan_app"
PLUGIN_NS = "default"
OTHER_PLUGIN_NS = "other"


class RegistrationStubPlugin(PluginBase):
    """Minimal plugin so the real registration seam can be exercised without any I/O."""

    async def get_updates(self):
        pass

    async def get_complete_state(self):
        return {}


def plugin_entry(active: bool) -> dict:
    return {
        "object": object(),
        "active": active,
        "name": "test",
    }


def assert_app_running(ad, app_name: str, msg: str) -> None:
    match ad.app_management.objects.get(app_name):
        case ManagedObject(type="app", running=True):
            return
        case _:
            pytest.fail(msg)


async def start_coordinated(apps, app_name: str):
    completed = asyncio.Event()

    async def no_op() -> None:
        pass

    async def on_complete(_operation) -> None:
        completed.set()

    managed = apps.objects.get(app_name)
    operation = await apps.submit_lifecycle_operation(
        app_name,
        "start",
        managed.id if managed else None,
        apps.app_config.root[app_name]._lifecycle_revision,
        uuid.uuid4().hex,
        impact_revision=apps.get_lifecycle_impact(app_name, "start")["impact_revision"],
        before_execute=no_op,
        on_accepted=no_op,
        on_complete=on_complete,
    )
    await asyncio.wait_for(completed.wait(), timeout=2)
    return operation


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("fail_prerequisite", [False, True])
async def test_plugin_restoration_orders_shared_dependencies_during_scanner(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    fail_prerequisite: bool,
) -> None:
    dependencies = {
        "plugin_root": [],
        "plugin_left": ["plugin_root"],
        "plugin_right": ["plugin_root"],
        "plugin_shared": ["plugin_left", "plugin_right"],
        "plugin_leaf": ["plugin_shared"],
        "plugin_manual": [],
    }
    configs = {
        name: {"module": "hello", "class": "HelloWorld", "dependencies": deps}
        for name, deps in dependencies.items()
    }
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=True)
        monkeypatch.setattr(ad.plugins, "get_plugin_from_namespace", lambda _namespace: "test")
        monkeypatch.setattr(ad.plugins, "get_plugin_cfg", lambda _name: type("Config", (), {"namespace": PLUGIN_NS})())
        assert await apps.stop_app("plugin_manual", delete=False, manual_stop=True)
        success, stopped = await apps.stop_plugin_affected_apps("test")
        assert success and set(stopped) == set(dependencies) - {"plugin_manual"}
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = False
        await apps.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True

        entered = asyncio.Event()
        release = asyncio.Event()
        attempts: list[str] = []
        completed: list[str] = []
        original_initialize = apps.initialize_app
        original_start = apps.start_app

        async def initialize(name):
            if name == "plugin_root":
                entered.set()
                await release.wait()
            if name == "plugin_left" and fail_prerequisite:
                raise RuntimeError("intentional initialization failure")
            await original_initialize(name)
            completed.append(name)

        async def start(name, **kwargs):
            attempts.append(name)
            return await original_start(name, **kwargs)

        monkeypatch.setattr(apps, "initialize_app", initialize)
        monkeypatch.setattr(apps, "start_app", start)
        recovery = asyncio.create_task(apps.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART))
        scanner = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            scanner = asyncio.create_task(apps.check_app_updates())
            await asyncio.sleep(0)
            assert attempts == ["plugin_root"]
            release.set()
            await asyncio.wait_for(recovery, 5)
            await asyncio.wait_for(scanner, 5)
        finally:
            release.set()
            if not recovery.done():
                await asyncio.wait_for(recovery, 5)
            if scanner is not None and not scanner.done():
                await asyncio.wait_for(scanner, 5)

        assert "plugin_manual" not in attempts
        assert not apps.is_app_running("plugin_manual")
        if fail_prerequisite:
            assert "plugin_shared" not in attempts
            assert "plugin_leaf" not in attempts
            assert not apps.is_app_running("plugin_shared")
            assert not apps.is_app_running("plugin_leaf")
            monkeypatch.setattr(apps, "initialize_app", original_initialize)
            operation = await start_coordinated(apps, "plugin_left")
            assert operation.status == "succeeded"
            assert apps.is_app_running("plugin_shared")
            assert apps.is_app_running("plugin_leaf")
        else:
            assert set(completed) == set(dependencies) - {"plugin_manual"}
            positions = {name: index for index, name in enumerate(completed)}
            assert all(positions[dep] < positions[name] for name in completed for dep in dependencies[name])


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("nested_scan", [False, True])
async def test_plugin_restoration_waits_for_overlapping_app_initialization(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    nested_scan: bool,
) -> None:
    configs = {
        "plugin_root": {"module": "hello", "class": "HelloWorld"},
        "plugin_child": {"module": "hello", "class": "HelloWorld", "dependencies": ["plugin_root"]},
    }
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=True)
        monkeypatch.setattr(ad.plugins, "get_plugin_from_namespace", lambda _namespace: "test")
        monkeypatch.setattr(ad.plugins, "get_plugin_cfg", lambda _name: type("Config", (), {"namespace": PLUGIN_NS})())
        success, _ = await apps.stop_plugin_affected_apps("test")
        assert success
        await apps.create_app_object("plugin_root")
        entered = asyncio.Event()
        release = asyncio.Event()
        child_started = asyncio.Event()
        original_initialize = apps.initialize_app

        async def initialize(name):
            if name == "plugin_root":
                entered.set()
                await release.wait()
                if nested_scan:
                    await apps.check_app_updates()
            elif name == "plugin_child":
                child_started.set()
            await original_initialize(name)

        monkeypatch.setattr(apps, "initialize_app", initialize)
        primary = asyncio.create_task(apps.start_app("plugin_root"))
        recovery = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            recovery = asyncio.create_task(apps.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART))
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(recovery), 0.5)
            assert not child_started.is_set()
            release.set()
            await asyncio.wait_for(primary, 5)
            await asyncio.wait_for(recovery, 5)
            assert child_started.is_set()
            assert apps.is_app_running("plugin_child")
        finally:
            release.set()
            if not primary.done():
                await asyncio.wait_for(primary, 5)
            if recovery is not None and not recovery.done():
                await asyncio.wait_for(recovery, 5)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("plugin_class", [HassPlugin, MqttPlugin])
@pytest.mark.parametrize("fail_root", [False, True])
async def test_plugin_notification_reports_actual_restoration(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    plugin_class,
    fail_root: bool,
) -> None:
    configs = {
        "plugin_root": {"module": "hello", "class": "HelloWorld"},
        "plugin_child": {"module": "hello", "class": "HelloWorld", "dependencies": ["plugin_root"]},
    }
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        plugin_name = "HASS" if plugin_class is HassPlugin else "MQTT"
        config = PluginConfig(name=plugin_name, type="dummy", namespace=PLUGIN_NS)
        ad.plugins.config[plugin_name] = config
        plugin = object.__new__(plugin_class)
        PluginBase.__init__(plugin, ad, plugin_name, config)
        if plugin_class is HassPlugin:
            plugin.ws = None
            plugin.session = None
        if plugin_class is MqttPlugin:
            plugin.subscription_owners = {}
            plugin.mqtt_connected = False
            plugin.mqtt_client = SimpleNamespace(loop_stop=lambda: None)
        plugin.first_time = False
        plugin.ready_event.set()
        ad.plugins._register_plugin(plugin_name, plugin, PLUGIN_NS)
        success, _ = await apps.stop_plugin_affected_apps(plugin_name)
        assert success
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = False

        entered = asyncio.Event()
        release = asyncio.Event()
        original_initialize = apps.initialize_app

        async def initialize(name):
            if name == "plugin_root":
                entered.set()
                await release.wait()
                if fail_root:
                    raise RuntimeError("intentional initialization failure")
            await original_initialize(name)

        monkeypatch.setattr(apps, "initialize_app", initialize)
        operation = PluginLifecycleOperation(plugin_name, "reconnect", plugin.generation, status="running")
        ad.plugins._plugin_lifecycle_operations.append(operation)
        ad.plugins._active_plugin_lifecycle_operations[plugin_name] = operation
        await plugin.notify_plugin_started({}, {})
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert operation.status == "running"
            release.set()
            async with asyncio.timeout(5):
                while operation.status == "running":
                    await asyncio.sleep(0)
            assert operation.status == ("partial" if fail_root else "succeeded")
            effects = {effect["app"]: effect["status"] for effect in operation.effects}
            assert effects == {
                "plugin_root": "failed" if fail_root else "succeeded",
                "plugin_child": "blocked" if fail_root else "succeeded",
            }
            assert apps.is_app_running("plugin_child") is not fail_root
        finally:
            release.set()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_hass_restart_dispatches_restored_app_services_to_replacement(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configs = {
        "plugin_root": {"module": "hello", "class": "HelloWorld"},
        "plugin_child": {"module": "hello", "class": "HelloWorld", "dependencies": ["plugin_root"]},
        "plugin_manual": {"module": "hello", "class": "HelloWorld"},
    }
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        cfg = HASSConfig(name="HASS", type="hass", namespace=PLUGIN_NS, token="fixture", ha_url="http://hass.invalid", enable_started_event=False)
        ad.plugins.config["HASS"] = cfg
        old = HassPlugin(ad, "HASS", cfg)
        old.first_time = False
        old.ready_event.set()
        old.connect_event.set()
        ad.plugins._register_plugin("HASS", old, PLUGIN_NS)
        cached_api = Hass(ad, apps.app_config.root["plugin_manual"])
        assert cached_api._plugin is old
        assert await apps.stop_app("plugin_manual", delete=False, manual_stop=True)

        calls = []
        initializations = []
        services_entered = asyncio.Event()
        services_release = asyncio.Event()
        stop_entered = asyncio.Event()
        stop_release = asyncio.Event()
        original_initialize = apps.initialize_app
        original_stop_affected = apps.stop_plugin_affected_apps

        async def send(plugin, **request):
            if request["type"] == "get_services":
                if plugin is not old:
                    services_entered.set()
                    await services_release.wait()
                services = {"set_temperature": {"description": "fixture"}}
                if plugin is old:
                    services["retired_only"] = {}
                return {"success": True, "result": {"climate": services}}
            if request["type"] == "subscribe_events":
                return {"success": True, "ad_duration": 0}
            if request["type"] == "get_config":
                return {"success": True, "result": {"state": "RUNNING"}}
            if request["type"] == "get_states":
                return {"success": True, "result": []}
            if request["type"] == "ping":
                assert plugin is not old
                return {"ad_status": "OK", "ad_duration": 0.125}
            if request["type"] == "call_service":
                calls.append((plugin, request))
                return {"success": True}
            raise AssertionError(request)

        async def initialize(name):
            await original_initialize(name)
            initializations.append(name)
            result = await ADAPI.call_service.__wrapped__(
                apps.objects[name].object, "climate/set_temperature", temperature=21
            )
            assert result == {"success": True}

        async def updates(plugin):
            plugin.start = perf_counter()
            plugin.connect_event.set()
            await plugin.__post_auth__()
            await asyncio.Event().wait()

        async def stop_affected(name):
            stop_entered.set()
            await stop_release.wait()
            return await original_stop_affected(name)

        def no_maintenance(_plugin, coro, *, name):
            coro.close()

        monkeypatch.setattr(HassPlugin, "websocket_send_json", send)
        monkeypatch.setattr(HassPlugin, "get_updates", updates)
        monkeypatch.setattr(HassPlugin, "_create_maintenance_task", no_maintenance)
        monkeypatch.setattr(apps, "initialize_app", initialize)
        monkeypatch.setattr(apps, "stop_plugin_affected_apps", stop_affected)
        await old.get_hass_services()
        ad.services.register_service(
            PLUGIN_NS, "climate", "wrapped_retired", functools.partial(old.call_plugin_service), silent=True
        )
        async def unrelated_service(_namespace, _domain, _service, _data):
            return "unrelated"

        ad.services.register_service(PLUGIN_NS, "climate", "unrelated", unrelated_service, silent=True)
        assert ad.services.services[PLUGIN_NS]["climate"]["set_temperature"]["callback"].__self__ is old
        old_task = asyncio.create_task(asyncio.Event().wait())
        ad.plugins._plugin_tasks["HASS"] = old_task
        operation = await ad.plugins.submit_plugin_lifecycle("HASS", "restart", generation=old.generation)
        try:
            await asyncio.wait_for(stop_entered.wait(), 5)
            assert old.administrative_disconnect
            assert not ad.plugins.plugin_objs[PLUGIN_NS]["active"]
            await old.notify_plugin_started({}, {})
            assert not ad.plugins.plugin_objs[PLUGIN_NS]["active"]
            assert await ad.services.call_service(
                PLUGIN_NS, "climate", "set_temperature", {"temperature": 18}
            ) == {"success": True}
            assert calls.pop()[0] is old
            stop_release.set()
            await asyncio.wait_for(services_entered.wait(), 5)
            replacement = ad.plugins.get_plugin_object(PLUGIN_NS)
            assert replacement is not old
            assert replacement.is_ready and not ad.plugins.plugin_objs[PLUGIN_NS]["active"]
            assert operation.status == "running"
            await apps.check_app_updates()
            assert initializations == []
            services_release.set()
            async with asyncio.timeout(5):
                while operation.status == "running":
                    await asyncio.sleep(0)
            assert old_task.cancelled()
            assert old.administrative_disconnect
            assert operation.status == "succeeded"
            assert not ad.plugins._plugin_tasks["HASS"].done()
            assert initializations == ["plugin_root", "plugin_child"]
            assert len(calls) == 2 and all(plugin is replacement for plugin, _ in calls)
            assert ad.services.services[PLUGIN_NS]["climate"]["set_temperature"]["callback"].__self__ is replacement
            assert "retired_only" not in ad.services.services[PLUGIN_NS]["climate"]
            assert "wrapped_retired" not in ad.services.services[PLUGIN_NS]["climate"]
            assert await ad.services.call_service(PLUGIN_NS, "climate", "unrelated", {}) == "unrelated"
            assert cached_api._plugin is replacement
            assert cached_api.get_service_info("climate/set_temperature") == {"description": "fixture"}
            assert await Hass.ping.__wrapped__(cached_api) == 0.125
            await old.get_hass_services()
            assert ad.services.services[PLUGIN_NS]["climate"]["set_temperature"]["callback"].__self__ is replacement
            await old.notify_plugin_started({}, {})
            assert ad.plugins.get_plugin_object(PLUGIN_NS) is replacement
            assert ad.plugins.plugin_objs[PLUGIN_NS]["active"]
            assert not apps.is_app_running("plugin_manual")
        finally:
            stop_release.set()
            services_release.set()
            task = ad.plugins._plugin_tasks.get("HASS")
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_mqtt_restart_restores_generation_owned_shared_subscriptions(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configs = {
        "plugin_root": {"module": "hello", "class": "HelloWorld"},
        "plugin_child": {"module": "hello", "class": "HelloWorld", "dependencies": ["plugin_root"]},
        "plugin_manual": {"module": "hello", "class": "HelloWorld"},
    }

    class Client:
        def __init__(self, **_kwargs):
            self.subscriptions = []
            self.unsubscriptions = []
            self.loop_stops = 0
            self.disconnects = 0

        def subscribe(self, topic, qos):
            self.subscriptions.append((topic, qos))
            return (0, 1)

        def unsubscribe(self, topic):
            self.unsubscriptions.append(topic)
            return (0, 1)

        def publish(self, *_args, **_kwargs):
            return (0, 1)

        def disconnect(self):
            self.disconnects += 1

        def loop_stop(self):
            self.loop_stops += 1

    monkeypatch.setattr("appdaemon.plugins.mqtt.mqttplugin.mqtt.Client", Client)
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        cfg = MQTTConfig(
            name="MQTT", type="mqtt", namespace=PLUGIN_NS, client_host="broker.invalid",
            client_topics=["configured/topic", "shared/topic"], birth_topic="birth", will_topic="will",
        )
        ad.plugins.config["MQTT"] = cfg
        old = MqttPlugin(ad, "MQTT", cfg)
        old.first_time = False
        old.mqtt_connect_event = asyncio.Event()
        ad.plugins._register_plugin("MQTT", old, PLUGIN_NS)
        old.mqtt_on_connect(old.mqtt_client, None, None, 0)
        old.ready_event.set()
        old_generations = {}
        for name in ("plugin_root", "plugin_child"):
            app = apps.objects[name].object
            old_generations[name] = apps.objects[name].id
            await ADAPI.call_service.__wrapped__(app, "mqtt/subscribe", topic="shared/topic")
        assert await apps.stop_app("plugin_manual", delete=False, manual_stop=True)

        connection_entered = asyncio.Event()
        connection_release = asyncio.Event()
        restoration_scan_finished = asyncio.Event()
        initializations = []
        original_initialize = apps.initialize_app
        original_check_updates = apps.check_app_updates

        async def check_updates(**kwargs):
            result = await original_check_updates(**kwargs)
            if kwargs.get("plugin_ns") == PLUGIN_NS:
                restoration_scan_finished.set()
            return result

        async def initialize(name):
            await original_initialize(name)
            initializations.append(name)
            result = await ADAPI.call_service.__wrapped__(
                apps.objects[name].object, "mqtt/subscribe", topic="shared/topic"
            )
            assert result[0] == 0

        async def updates(plugin):
            connection_entered.set()
            await connection_release.wait()
            plugin.mqtt_connect_event = asyncio.Event()
            plugin.mqtt_on_connect(plugin.mqtt_client, None, None, 0)
            plugin.ready_event.set()
            await plugin.notify_plugin_started(plugin.get_metadata(), await plugin.get_complete_state())
            await asyncio.Event().wait()

        monkeypatch.setattr(apps, "initialize_app", initialize)
        monkeypatch.setattr(apps, "check_app_updates", check_updates)
        monkeypatch.setattr(MqttPlugin, "get_updates", updates)
        old_task = asyncio.create_task(asyncio.Event().wait())
        ad.plugins._plugin_tasks["MQTT"] = old_task
        operation = await ad.plugins.submit_plugin_lifecycle("MQTT", "restart", generation=old.generation)
        try:
            await asyncio.wait_for(connection_entered.wait(), 5)
            replacement = ad.plugins.get_plugin_object(PLUGIN_NS)
            assert replacement is not old and not replacement.is_ready
            assert not ad.plugins.plugin_objs[PLUGIN_NS]["active"]
            await apps.check_app_updates()
            assert initializations == [] and operation.status == "running"
            connection_release.set()
            async with asyncio.timeout(5):
                await restoration_scan_finished.wait()
                while operation.status == "running":
                    await asyncio.sleep(0)
            assert operation.status == "succeeded"
            assert initializations == ["plugin_root", "plugin_child"]
            assert old_task.cancelled()
            assert old.mqtt_client.loop_stops == 1 and old.mqtt_client.disconnects == 1
            assert cfg.client_topics == ["configured/topic", "shared/topic"]
            assert replacement.subscription_owners["shared/topic"] == {
                ("plugin", replacement.generation),
                *(("app", f"{name}:{apps.objects[name].id}") for name in initializations),
            }
            assert all(apps.objects[name].id != old_generations[name] for name in initializations)
            assert ("configured/topic", cfg.client_qos) in replacement.mqtt_client.subscriptions
            assert ("shared/topic", cfg.client_qos) in replacement.mqtt_client.subscriptions
            for service in ("subscribe", "unsubscribe", "publish"):
                assert ad.services.services[PLUGIN_NS]["mqtt"][service]["callback"].__self__ is replacement
            old.mqtt_on_connect(old.mqtt_client, None, None, 0)
            assert ad.services.services[PLUGIN_NS]["mqtt"]["subscribe"]["callback"].__self__ is replacement
            child_generation = apps.objects["plugin_child"].id
            assert await apps.stop_app("plugin_child", delete=True, manual_stop=True)
            assert ("app", f"plugin_child:{child_generation}") not in replacement.subscription_owners["shared/topic"]
            assert ("app", f"plugin_root:{apps.objects['plugin_root'].id}") in replacement.subscription_owners["shared/topic"]
            assert ("plugin", replacement.generation) in replacement.subscription_owners["shared/topic"]
            assert "shared/topic" not in replacement.mqtt_client.unsubscriptions
            assert not apps.is_app_running("plugin_manual")
        finally:
            connection_release.set()
            task = ad.plugins._plugin_tasks.get("MQTT")
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_requires_running_prerequisite(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld", "disable": True},
        ANOTHER_APP: {"module": "hello", "class": "HelloWorld", "dependencies": [APP_NAME]},
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert APP_NAME not in apps.objects
        await apps.create_app_object(ANOTHER_APP)

        with pytest.raises(DependencyNotRunning):
            await apps.start_app(ANOTHER_APP)
        assert apps.lifecycle_operations[-1].status == "blocked"
        assert not apps.is_app_running(ANOTHER_APP)

        await apps.create_app_object(APP_NAME)
        await apps.start_app(APP_NAME)
        await apps.start_app(ANOTHER_APP)
        assert apps.is_app_running(ANOTHER_APP)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_inactive_plugin_blocks_normal_restart(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """A NORMAL update pass must not restart apps of a plugin marked inactive."""
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs, loggers=["_app_management"]) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"

        # Simulate plugin failure like notify_plugin_stopped does
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)

        # Mimic PLUGIN_FAILED stopping the app
        stopped = await ad.app_management.stop_app(APP_NAME, delete=True)
        assert stopped, "sanity: app should stop cleanly"
        assert APP_NAME not in ad.app_management.objects

        caplog.clear()

        # NORMAL pass from the utility loop while the plugin is down
        ad.utility.app_update_event.clear()
        await ad.app_management.check_app_updates()

        assert APP_NAME not in ad.app_management.objects, "NORMAL pass should not repopulate init while a plugin is inactive"
        assert "Skipping init repopulation" in caplog.text, "guard branch should log skipping init repopulation"
        assert not any(r.levelname == "ERROR" for r in caplog.records), "no errors expected while guard is active"

        # PLUGIN_RESTART after reconnection starts the app again. Mirror notify_plugin_started,
        # which sets active=True before scheduling PLUGIN_RESTART.
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, APP_NAME, "app should be running after PLUGIN_RESTART")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_plugin_restart_starts_apps(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """Wait for all plugins to reconnect before starting apps recovered from a snapshot.

    The app's ManagedObject is deleted by the failed plugin, so the final reconnect must repopulate
    and start it after the partial reconnect has consumed its snapshot.
    """
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"

        # The failing plugin and a second, still-inactive plugin
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = {"object": None, "active": False, "name": "other"}

        # PLUGIN_FAILED with the plugin inactive exercises _stop_plugin_apps and the snapshot
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert APP_NAME not in ad.app_management.objects, "sanity: PLUGIN_FAILED should stop the app"
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "sanity: snapshot should be recorded"

        # A partial reconnect must not start apps while any plugin remains inactive.
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        assert ad.plugins.any_plugin_inactive(), "sanity: guard should still be on"
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"

        # Snapshot for this namespace is consumed on restart
        assert PLUGIN_NS not in ad.app_management.stopped_plugin_apps

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, APP_NAME, "app should start after the final plugin reconnects")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("dependency", ["none", "stopped", "recreated", "failure_pending"])
async def test_plugin_restart_isolated_to_namespace(configured_appdaemon: ConfiguredAppDaemonFunc, dependency: str) -> None:
    """Restarting one plugin must not start apps snapshotted for a different, still-failed plugin."""
    dependencies = [] if dependency == "none" else [ANOTHER_APP]
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld", "dependencies": dependencies},
        ANOTHER_APP: {"module": "hello", "class": "HelloWorld"},
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"
        assert ANOTHER_APP in ad.app_management.objects, "sanity: app should start initially"

        # The other plugin failed earlier and stopped another_app; it's still down
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = {"object": None, "active": False, "name": "other"}
        ad.app_management.objects[ANOTHER_APP].object.namespace = OTHER_PLUGIN_NS
        if dependency != "failure_pending":
            stopped = await ad.app_management.stop_app(ANOTHER_APP, delete=True)
            assert stopped, "sanity: app should stop cleanly"
        # Hand-injected because a real PLUGIN_FAILED pass for ns "other" can't be driven here: it
        # requires app objects with that namespace, but apps only get a non-default namespace via
        # set_namespace in their own initialize, which HelloWorld doesn't do. This simulates what
        # notify_plugin_stopped for that plugin would have recorded.
            ad.app_management.stopped_plugin_apps[OTHER_PLUGIN_NS] = {ANOTHER_APP}

        # Now the default plugin fails; drive the real stop path
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert APP_NAME not in ad.app_management.objects, "sanity: PLUGIN_FAILED should stop the app"
        # another_app was already gone, so it must not leak into this namespace's snapshot
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "only directly stopped apps belong to the snapshot"
        if dependency == "recreated":
            assert await ad.app_management.create_app_object(ANOTHER_APP) is not None

        # The default plugin reconnects while the other is still inactive
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        # Its own snapshot is consumed but starts wait until every plugin is active.
        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
        assert PLUGIN_NS not in ad.app_management.stopped_plugin_apps

        if dependency == "failure_pending":
            await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        if dependency == "recreated":
            assert not ad.app_management.objects[ANOTHER_APP].running
            await ad.app_management.stop_app(ANOTHER_APP, delete=True)

        # ...while the other plugin's snapshotted app stays stopped — no cross-plugin leaks
        assert ANOTHER_APP not in ad.app_management.objects, "app of the still-inactive plugin must not be started"
        assert ad.app_management.stopped_plugin_apps[OTHER_PLUGIN_NS] == {ANOTHER_APP}, "snapshot of the other plugin must be untouched"

        # Other plugin still down, so the guard keeps NORMAL passes from starting its app
        ad.utility.app_update_event.clear()
        await ad.app_management.check_app_updates()
        assert ANOTHER_APP not in ad.app_management.objects, "NORMAL pass must not start the other plugin's app"
        assert ad.app_management.stopped_plugin_apps[OTHER_PLUGIN_NS] == {ANOTHER_APP}, "snapshot of the other plugin must survive the NORMAL pass"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, ANOTHER_APP, "the other plugin's app should now start")
        assert_app_running(ad, APP_NAME, "the first app should run once its dependencies are available")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "change",
    [
        "delete_dependency",
        "delete_and_edit",
        "delete_file",
        "delete_disabled",
        "delete_dependency_of_disabled",
        "add_during_outage",
        "edit_during_outage",
        "add_on_partial_reconnect",
        "add_prerequisite_on_partial_reconnect",
    ],
)
async def test_config_changes_stop_or_defer_apps(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path, change: str) -> None:
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", tmp_path / "hello.py")
    config = tmp_path / "apps.yaml"
    base = {"module": "hello", "class": "HelloWorld"}
    configs = {APP_NAME: base.copy()}
    if change in {"delete_dependency", "delete_file"}:
        configs[ANOTHER_APP] = {**base, "dependencies": [APP_NAME]}
    elif change == "delete_dependency_of_disabled":
        configs[ANOTHER_APP] = {**base, "disable": True, "dependencies": [APP_NAME]}
    elif change in {"delete_and_edit", "delete_disabled"}:
        configs[ANOTHER_APP] = base.copy()
    if change == "delete_disabled":
        configs[APP_NAME]["disable"] = True
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(app_cfgs=initial, extra_ad_cfg={"app_dir": tmp_path}) as (ad, _):
        await ad.utility.app_update_event.wait()
        if change == "delete_disabled":
            await ad.app_management.create_app_object(APP_NAME)
            await ad.app_management.start_app(APP_NAME)
        if change == "delete_dependency_of_disabled":
            await ad.app_management.create_app_object(ANOTHER_APP)
            await ad.app_management.start_app(ANOTHER_APP)
            assert_app_running(ad, ANOTHER_APP, "disabled dependent should have been started manually")
        assert_app_running(ad, APP_NAME, "initial app should be running")
        if change.startswith("delete"):
            del configs[APP_NAME]
            if change == "delete_and_edit":
                configs[ANOTHER_APP]["my_kwarg"] = "edited"
        else:
            namespace = OTHER_PLUGIN_NS if change == "edit_during_outage" else PLUGIN_NS
            ad.plugins.plugin_objs[namespace] = plugin_entry(active=False)
            await ad.app_management.check_app_updates(plugin_ns=namespace, mode=UpdateMode.PLUGIN_FAILED)
            name = APP_NAME if change == "edit_during_outage" else ANOTHER_APP
            configs[name] = {**base, "my_kwarg": "edited"}
            if change == "add_prerequisite_on_partial_reconnect":
                configs[APP_NAME]["dependencies"] = [ANOTHER_APP]

        if change == "delete_file":
            config.unlink()
        else:
            config.write_text(yaml.safe_dump(configs))
        if change in {"add_on_partial_reconnect", "add_prerequisite_on_partial_reconnect"}:
            ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
            ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)
            await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
            assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
            assert ANOTHER_APP not in ad.app_management.objects
            ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
            await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
            assert_app_running(ad, ANOTHER_APP, "the new app should start once both plugins are active")
            assert_app_running(ad, APP_NAME, "the original app should run once its prerequisites are available")
            return

        await ad.app_management.check_app_updates()
        assert APP_NAME not in ad.app_management.objects
        if change in {"delete_and_edit", "delete_disabled"}:
            assert_app_running(ad, ANOTHER_APP, "the non-deleted app should be running")
        else:
            assert ANOTHER_APP not in ad.app_management.objects

        if change in {"delete_dependency", "delete_file"}:
            configs[APP_NAME] = base.copy()
            config.write_text(yaml.safe_dump(configs))
            await ad.app_management.check_app_updates()
            assert_app_running(ad, APP_NAME, "deleted app should start after its config returns")
            assert_app_running(ad, ANOTHER_APP, "dependent app should start after its dependency returns")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("first_failure", [PLUGIN_NS, OTHER_PLUGIN_NS])
async def test_overlapping_plugin_failures_keep_dependent_stopped(configured_appdaemon: ConfiguredAppDaemonFunc, first_failure: str) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        ANOTHER_APP: {"module": "hello", "class": "HelloWorld", "dependencies": [APP_NAME]},
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.app_management.objects[ANOTHER_APP].object.namespace = OTHER_PLUGIN_NS
        failures = [first_failure, OTHER_PLUGIN_NS if first_failure == PLUGIN_NS else PLUGIN_NS]
        for namespace in failures:
            ad.plugins.plugin_objs[namespace] = plugin_entry(active=False)
            await ad.app_management.check_app_updates(plugin_ns=namespace, mode=UpdateMode.PLUGIN_FAILED)

        assert not ad.app_management.objects.keys() & app_cfgs.keys()
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
        assert ANOTHER_APP not in ad.app_management.objects, "partial reconnect must not start apps"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, ANOTHER_APP, "the dependent should recover once both plugins are active")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("change", ["none", "config", "remove_config_key", "code"])
async def test_partial_reconnect_checks_prerequisite_ownership(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path, change: str) -> None:
    source = tmp_path / "plugin_guard_prerequisite.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    configs = {
        APP_NAME: {"module": source.stem, "class": "HelloWorld", "dependencies": [ANOTHER_APP]},
        ANOTHER_APP: {"module": source.stem, "class": "NamespacedHelloWorld", "plugin_namespace": OTHER_PLUGIN_NS},
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(app_cfgs=initial, extra_ad_cfg={"app_dir": tmp_path}) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert ad.app_management.objects[ANOTHER_APP].object.namespace == OTHER_PLUGIN_NS
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=True)
        ad.plugins.plugin_objs["unrelated"] = plugin_entry(active=False)
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)

        updates = UpdateActions()
        updates.apps.reload.add(ANOTHER_APP)
        await ad.app_management.check_app_updates(update_actions=updates)
        assert ANOTHER_APP not in ad.app_management.objects
        if change == "config":
            configs[ANOTHER_APP]["plugin_namespace"] = "unrelated"
            config.write_text(yaml.safe_dump(configs))
        elif change == "remove_config_key":
            del configs[ANOTHER_APP]["plugin_namespace"]
            config.write_text(yaml.safe_dump(configs))
        elif change == "code":
            source.write_text(source.read_text().replace(
                'self.args.get("plugin_namespace", "unrelated")', '"unrelated"'
            ))

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert not ad.app_management.objects.keys() & configs.keys(), "partial reconnect must not start apps"
        assert (ANOTHER_APP in ad.app_management.stale_namespace_apps) == (change != "none")
        ad.plugins.plugin_objs["unrelated"]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns="unrelated", mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, ANOTHER_APP, "the prerequisite can start after full recovery")
        expected_namespace = OTHER_PLUGIN_NS if change == "none" else "unrelated"
        assert ad.app_management.objects[ANOTHER_APP].object.namespace == expected_namespace
        assert_app_running(ad, APP_NAME, "the app can now start with its prerequisite")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_blocked_candidate_does_not_start_orphan_prerequisite(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld", "dependencies": [ANOTHER_APP]},
        ANOTHER_APP: {"module": "hello", "class": "HelloWorld", "dependencies": [ORPHAN_APP]},
        ORPHAN_APP: {"module": "hello", "class": "HelloWorld"},
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.app_management.objects[ANOTHER_APP].object.namespace = OTHER_PLUGIN_NS
        ad.app_management.objects[ORPHAN_APP].object.namespace = "third"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        await ad.app_management.stop_app(ORPHAN_APP, delete=True)

        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert APP_NAME not in ad.app_management.objects
        assert ORPHAN_APP not in ad.app_management.objects, "a blocked dependent must not start its unused prerequisite"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, ORPHAN_APP, "the prerequisite should start with its dependent branch")
        assert_app_running(ad, ANOTHER_APP, "the dependent should recover")
        assert_app_running(ad, APP_NAME, "the root app should recover")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_overlapping_failures_keep_namespace_from_before_terminate(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        ANOTHER_APP: {
            "module": "hello",
            "class": "RescopedOnTerminateHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
            "terminate_namespace": PLUGIN_NS,
            "dependencies": [APP_NAME],
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert ad.app_management.objects[ANOTHER_APP].object.namespace == OTHER_PLUGIN_NS

        for namespace in (PLUGIN_NS, OTHER_PLUGIN_NS):
            ad.plugins.plugin_objs[namespace] = plugin_entry(active=False)
            await ad.app_management.check_app_updates(plugin_ns=namespace, mode=UpdateMode.PLUGIN_FAILED)
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}
        assert ad.app_management.stopped_plugin_apps[OTHER_PLUGIN_NS] == {ANOTHER_APP}

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
        assert ANOTHER_APP not in ad.app_management.objects, "partial reconnect must not start apps"
        assert ad.app_management.stopped_plugin_apps[OTHER_PLUGIN_NS] == {ANOTHER_APP}

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, ANOTHER_APP, "the dependent's plugin is active")
        assert_app_running(ad, APP_NAME, "the prerequisite should recover with its dependent")
        assert ad.app_management.objects[ANOTHER_APP].object.namespace == OTHER_PLUGIN_NS


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_partial_reconnect_ignores_unverified_created_candidate(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        ANOTHER_APP: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
            "dependencies": [APP_NAME],
            "disable": True,
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)

        ad.app_management.app_config.root[ANOTHER_APP].disable = False
        assert await ad.app_management.create_app_object(ANOTHER_APP) is not None
        with pytest.raises(DependencyNotRunning):
            await ad.app_management.start_app(ANOTHER_APP)
        assert not ad.app_management.is_app_running(ANOTHER_APP)

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
        assert not ad.app_management.is_app_running(ANOTHER_APP), "unverified object must not be retried"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, APP_NAME, "the prerequisite should start after full recovery")
        assert not ad.app_management.is_app_running(ANOTHER_APP), "unverified object must not be retried"

        await ad.app_management.start_app(ANOTHER_APP)
        assert_app_running(ad, ANOTHER_APP, "manual retry should work once its prerequisite is running")
        assert ad.app_management.objects[ANOTHER_APP].object.namespace == OTHER_PLUGIN_NS


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_retained_namespace_recovers_prerequisite_without_seeding_stopped_app(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_cfgs = {
        APP_NAME: {
            "module": "hello",
            "class": "HelloWorld",
            "dependencies": [ANOTHER_APP],
        },
        ANOTHER_APP: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
        },
        ORPHAN_APP: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": "unrelated",
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.app_management.stop_app(ANOTHER_APP)
        await ad.app_management.stop_app(ORPHAN_APP)
        ad.plugins.plugin_objs["unrelated"] = plugin_entry(active=False)

        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
        assert not ad.app_management.is_app_running(ANOTHER_APP), "retained prerequisite must wait for full recovery"
        assert not ad.app_management.is_app_running(ORPHAN_APP), "manual stop must not become a reconnect seed"

        await ad.app_management.check_app_updates(plugin_ns="unrelated", mode=UpdateMode.PLUGIN_FAILED)
        assert ORPHAN_APP in ad.app_management.objects, "PLUGIN_FAILED must retain manually stopped apps"

        ad.plugins.plugin_objs["unrelated"]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns="unrelated", mode=UpdateMode.PLUGIN_RESTART)
        # Reconnection must not override an explicit stop, even for a prerequisite.
        assert not ad.app_management.is_app_running(ANOTHER_APP)
        assert not ad.app_management.is_app_running(APP_NAME)
        assert ad.app_management.get_app_dependency_status(APP_NAME)["blocked_by"] == [
            {"kind": "application", "name": ANOTHER_APP}
        ]
        assert not ad.app_management.is_app_running(ORPHAN_APP), "standalone manual stop must persist through plugin reconnect"
        assert (await start_coordinated(ad.app_management, ANOTHER_APP)).status == "succeeded"
        assert_app_running(ad, ANOTHER_APP, "explicit start should restore the prerequisite")
        assert_app_running(ad, APP_NAME, "dependent should recover after its prerequisite")
        assert not ad.app_management.is_app_running(ORPHAN_APP)

        await ad.app_management.stop_app(ANOTHER_APP)
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)
        ad.plugins.plugin_objs["unrelated"]["active"] = False
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert ANOTHER_APP in ad.app_management.objects
        assert not ad.app_management.is_app_running(ANOTHER_APP)
        assert APP_NAME not in ad.app_management.objects

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert not ad.app_management.is_app_running(ANOTHER_APP), "unrelated outage must block partial recovery"
        assert APP_NAME not in ad.app_management.objects, "unrelated outage must block partial recovery"

        ad.plugins.plugin_objs["unrelated"]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns="unrelated", mode=UpdateMode.PLUGIN_RESTART)
        assert not ad.app_management.is_app_running(ANOTHER_APP)
        assert not ad.app_management.is_app_running(APP_NAME)
        assert not ad.app_management.is_app_running(ORPHAN_APP), "standalone manual stop must persist"
        assert (await start_coordinated(ad.app_management, ANOTHER_APP)).status == "succeeded"
        assert_app_running(ad, ANOTHER_APP, "explicit start should restore the prerequisite")
        assert_app_running(ad, APP_NAME, "known dependent branch should recover after its prerequisite")
        assert not ad.app_management.is_app_running(ORPHAN_APP)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("retained_namespace", ["same", "cross"])
async def test_plugin_failure_preserves_retained_downstream_and_stops_its_dependents(
    configured_appdaemon: ConfiguredAppDaemonFunc, retained_namespace: str,
) -> None:
    retained_plugin_ns = PLUGIN_NS if retained_namespace == "same" else OTHER_PLUGIN_NS
    app_cfgs = {
        APP_NAME: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        },
        ANOTHER_APP: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": retained_plugin_ns,
            "dependencies": [APP_NAME],
        },
        ORPHAN_APP: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": "unrelated",
            "dependencies": [ANOTHER_APP],
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.app_management.stop_app(ANOTHER_APP)
        retained = ad.app_management.objects[ANOTHER_APP]
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=True)
        ad.plugins.plugin_objs["unrelated"] = plugin_entry(active=False)
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)

        assert ad.app_management.objects.get(ANOTHER_APP) is retained
        assert not retained.running, "retained app must stay manually stopped"
        assert APP_NAME not in ad.app_management.objects, "running plugin seed must stop"
        assert ORPHAN_APP not in ad.app_management.objects, "dependent downstream of retained app must stop"

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        assert APP_NAME not in ad.app_management.objects, "partial reconnect must not start apps"
        assert ad.app_management.objects.get(ANOTHER_APP) is retained
        assert not retained.running, "partial reconnect must preserve the manual stop"
        assert ORPHAN_APP not in ad.app_management.objects

        ad.plugins.plugin_objs["unrelated"]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns="unrelated", mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, APP_NAME, "prerequisite should recover after the final plugin reconnects")
        # A stopped intermediate app stays stopped; its dependent remains eligible.
        assert not ad.app_management.is_app_running(ANOTHER_APP)
        assert not ad.app_management.is_app_running(ORPHAN_APP)
        assert ad.app_management.get_app_dependency_status(ORPHAN_APP)["blocked_by"] == [
            {"kind": "application", "name": ANOTHER_APP}
        ]
        assert (await start_coordinated(ad.app_management, ANOTHER_APP)).status == "succeeded"
        assert_app_running(ad, ANOTHER_APP, "explicit start should restore the intermediate app")
        assert_app_running(ad, ORPHAN_APP, "downstream app should recover after its prerequisites")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_term_sort_ignores_cycles_outside_terminated_subgraph(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        ANOTHER_APP: {
            "module": "hello",
            "class": "HelloWorld",
            "dependencies": [APP_NAME],
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        rev_graph = ad.app_management.dependency_manager.app_deps.rev_graph
        rev_graph["unrelated_a"] = {"unrelated_b"}
        rev_graph["unrelated_b"] = {"unrelated_a"}

        actions = UpdateActions()
        actions.apps.term.add(APP_NAME)
        assert actions.apps.term_sort(ad.app_management.dependency_manager) == [ANOTHER_APP, APP_NAME]


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_plugin_restart_consumes_snapshot(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """A successful PLUGIN_RESTART must pop the namespace's snapshot, whatever it contained."""
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"

        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "sanity: snapshot should be recorded"

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        assert_app_running(ad, APP_NAME, "app should be running after PLUGIN_RESTART")
        assert PLUGIN_NS not in ad.app_management.stopped_plugin_apps, "snapshot key should be popped after restart"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_boot_with_registered_plugin_starts_apps(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """Apps must start on the initial NORMAL load even though a plugin was just registered.

    Two pins against the active=True registration:
    - the registration seam records an entry with "active": True that never counts as inactive
      (with the old active=False this assertion fails),
    - a boot where plugins are registered but not yet started does not block the initial load:
      empty plugin_objs and freshly registered ones alike must let the NORMAL pass start apps.
    """
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        # Pin the registration VALUE via the real seam a never-connected plugin goes through.
        # (Calling the full registration path requires importable plugin modules and an app
        # management entry plus a get_updates task, so the seam method is driven directly with the
        # same arguments the registration loop computes.) The plugin config must exist for
        # active_plugins/config lookups. The ready event is set to mirror a plugin that connected
        # successfully, matching the state the registration loop would see.
        cfg = PluginConfig(name="test", type="dummy")
        ad.plugins.config["test"] = cfg
        plugin = RegistrationStubPlugin(ad, "test", cfg)
        plugin.ready_event.set()
        ad.plugins._register_plugin("test", plugin, PLUGIN_NS)

        match entry := ad.plugins.plugin_objs[PLUGIN_NS]:
            case {"object": PluginBase(), "active": True, "name": "test"}:
                pass
            case _:
                pytest.fail(f"registration must record the plugin as active, got: {entry}")
        assert not ad.plugins.any_plugin_inactive(), "freshly registered plugin must not count as inactive"

        # Boot with no plugins registered yet (plugin_objs empty) doesn't block the initial load
        # either: drive the same NORMAL pass AppManagement.start() uses and pin the guard-off path.
        caplog.clear()
        await ad.app_management.check_app_updates()
        assert not any(
            "Skipping init repopulation" in r.getMessage() for r in caplog.records
        ), "guard must be off during an honest boot with no inactive plugins"
        assert_app_running(ad, APP_NAME, "app must start on the initial NORMAL pass with a registered plugin")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_plugin_failed_twice_merges_snapshot(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """A second PLUGIN_FAILED pass during the same outage must not drop the recorded snapshot."""
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"

        # First PLUGIN_FAILED pass: the app is still running, so it gets stopped and recorded
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert APP_NAME not in ad.app_management.objects, "sanity: PLUGIN_FAILED should stop the app"
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "sanity: snapshot should be recorded"

        # Second PLUGIN_FAILED pass: the app is already gone, so get_namespace_apps is empty. The
        # snapshot must survive via the setdefault+|= merge, not be overwritten with an empty set.
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "second pass must preserve the snapshot"

        # PLUGIN_RESTART after reconnection still starts it
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, APP_NAME, "app should be running after PLUGIN_RESTART")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_snapshot_filter_disabled_app(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """PLUGIN_RESTART must skip snapshotted apps whose config is now disabled."""
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"

        # Plugin fails and the app gets stopped and recorded
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "sanity: snapshot should be recorded"

        # While the plugin is down, someone disables the app's config
        ad.app_management.app_config.root[APP_NAME].disable = True

        # PLUGIN_RESTART must not start the disabled app (pop-time filter) and must not blow up in
        # start_sort on app names whose config is no longer active
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        match ad.app_management.objects.get(APP_NAME):
            case ManagedObject(type="app", running=True):
                pytest.fail("disabled app must not be started by PLUGIN_RESTART")
            case _:
                pass

        # Recovery here goes through the init repopulation in check_app_config_files, not the
        # snapshot: the snapshot for this namespace was already popped by the PLUGIN_RESTART above,
        # and the app's ManagedObject is gone, so the not-in-objects repopulation is what adds it
        # back now that the plugin (and thus the guard) is active again
        ad.app_management.app_config.root[APP_NAME].disable = False
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert_app_running(ad, APP_NAME, "re-enabled app should start on the next PLUGIN_RESTART")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_plugin_restart_merges_namespace_apps(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """PLUGIN_RESTART must union apps still present via get_namespace_apps with the snapshot.

    An app re-created while the plugin was down (e.g. created/edited during the outage) has a valid
    ManagedObject again, so get_namespace_apps finds it alongside the snapshot apps; the union must
    start everything without double-starting or raising.
    """
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert APP_NAME in ad.app_management.objects, "sanity: app should start initially"

        # Plugin fails and the app gets stopped and recorded
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)
        assert APP_NAME not in ad.app_management.objects, "sanity: PLUGIN_FAILED should stop the app"
        assert ad.app_management.stopped_plugin_apps[PLUGIN_NS] == {APP_NAME}, "sanity: snapshot should be recorded"

        # While the plugin is down, the app is re-created out of band (simulating a create/edit
        # during the outage): the ManagedObject exists again but the app isn't started
        assert await ad.app_management.create_app_object(APP_NAME) is not None, "sanity: app object should re-create"
        match ad.app_management.objects.get(APP_NAME):
            case ManagedObject(type="app", running=False):
                pass
            case _:
                pytest.fail("sanity: re-created app should exist but not be running")
        assert ad.app_management.get_namespace_apps(PLUGIN_NS) == {APP_NAME}, "sanity: namespace apps should contain the re-created app"

        # PLUGIN_RESTART with both sources present: snapshot union with get_namespace_apps
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        assert_app_running(ad, APP_NAME, "app must be running after the union restart, exactly once")
        assert not any(
            "Cannot start app" in r.getMessage() for r in caplog.records
        ), "the union must not attempt to double-start the app"
        assert PLUGIN_NS not in ad.app_management.stopped_plugin_apps, "snapshot should be consumed despite the union"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("manually_stop", [False, True])
async def test_recreated_snapshot_app_recovers_after_prerequisite_plugin(
    configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path, manually_stop: bool,
) -> None:
    source = tmp_path / "plugin_guard_two_outage.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_a_namespace = "plugin_guard_two_outage_a"
    app_b_namespace = "plugin_guard_two_outage_b"
    configs = {
        APP_NAME: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": app_a_namespace,
        },
        ANOTHER_APP: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": app_b_namespace,
            "dependencies": [APP_NAME],
        },
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert_app_running(ad, APP_NAME, "prerequisite should start initially")
        assert_app_running(ad, ANOTHER_APP, "dependent should start initially")

        ad.plugins.plugin_objs[app_a_namespace] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(
            plugin_ns=app_a_namespace,
            mode=UpdateMode.PLUGIN_FAILED,
        )
        assert APP_NAME not in ad.app_management.objects
        assert ANOTHER_APP not in ad.app_management.objects

        ad.plugins.plugin_objs[app_b_namespace] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(
            plugin_ns=app_b_namespace,
            mode=UpdateMode.PLUGIN_FAILED,
        )
        assert ad.app_management.stopped_plugin_apps[app_b_namespace] == {ANOTHER_APP}

        assert await ad.app_management.create_app_object(ANOTHER_APP) is not None
        ad.plugins.plugin_objs[app_b_namespace]["active"] = True
        await ad.app_management.check_app_updates(
            plugin_ns=app_b_namespace,
            mode=UpdateMode.PLUGIN_RESTART,
        )
        assert not ad.app_management.is_app_running(APP_NAME)
        assert not ad.app_management.is_app_running(ANOTHER_APP), "dependent must wait while prerequisite plugin is down"
        assert app_b_namespace not in ad.app_management.stopped_plugin_apps
        if manually_stop:
            assert await ad.app_management.stop_app(ANOTHER_APP)

        ad.plugins.plugin_objs[app_a_namespace]["active"] = True
        await ad.app_management.check_app_updates(
            plugin_ns=app_a_namespace,
            mode=UpdateMode.PLUGIN_RESTART,
        )
        assert_app_running(ad, APP_NAME, "prerequisite should recover when its plugin reconnects")
        if manually_stop:
            assert not ad.app_management.is_app_running(ANOTHER_APP), "explicitly stopped dependent must stay stopped"
        else:
            assert_app_running(ad, ANOTHER_APP, "recreated dependent should recover with its prerequisite")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_last_plugin_reconnect_keeps_unchanged_manual_stop_in_shared_config(
    configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path,
) -> None:
    source = tmp_path / "plugin_guard_shared_config.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    configs = {
        APP_NAME: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        },
        ANOTHER_APP: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
        },
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert await ad.app_management.stop_app(APP_NAME)
        assert not ad.app_management.is_app_running(APP_NAME)

        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=True)
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(
            plugin_ns=OTHER_PLUGIN_NS,
            mode=UpdateMode.PLUGIN_FAILED,
        )

        configs[ANOTHER_APP]["my_kwarg"] = "edited"
        config.write_text(yaml.safe_dump(configs))
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(
            plugin_ns=OTHER_PLUGIN_NS,
            mode=UpdateMode.PLUGIN_RESTART,
        )

        assert not ad.app_management.is_app_running(APP_NAME), "unchanged manual stop must survive sibling edit"
        assert_app_running(ad, ANOTHER_APP, "edited sibling should recover on the last plugin reconnect")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("change", ["config", "code"])
async def test_stale_recreated_snapshot_recovers_on_final_reconnect(
    configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path, change: str,
) -> None:
    source = tmp_path / f"plugin_guard_stale_{change}.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    configs = {
        APP_NAME: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        }
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(
            plugin_ns=PLUGIN_NS,
            mode=UpdateMode.PLUGIN_FAILED,
        )
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)

        if change == "config":
            configs[APP_NAME]["plugin_namespace"] = "new_namespace"
            config.write_text(yaml.safe_dump(configs))
        else:
            source.write_text(source.read_text().replace(
                'self.namespace = self.args.get("plugin_namespace", "unrelated")',
                'self.namespace = "new_namespace"',
            ))
        await ad.app_management.check_app_updates()
        assert await ad.app_management.create_app_object(APP_NAME) is not None
        assert not ad.app_management.is_app_running(APP_NAME)

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(
            plugin_ns=PLUGIN_NS,
            mode=UpdateMode.PLUGIN_RESTART,
        )
        assert not ad.app_management.is_app_running(APP_NAME), "stale app must wait during partial reconnect"
        assert PLUGIN_NS not in ad.app_management.stopped_plugin_apps

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(
            plugin_ns=OTHER_PLUGIN_NS,
            mode=UpdateMode.PLUGIN_RESTART,
        )
        assert_app_running(ad, APP_NAME, "deferred stale app should recover when all plugins are active")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_python_only_reload_stops_manually_started_disabled_dependent_first(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prerequisite_module = tmp_path / "plugin_guard_reload_prerequisite.py"
    dependent_module = tmp_path / "plugin_guard_reload_dependent.py"
    source = Path(__file__).parents[1] / "conf/apps/hello.py"
    copyfile(source, prerequisite_module)
    copyfile(source, dependent_module)
    app_cfgs = {
        APP_NAME: {
            "module": prerequisite_module.stem,
            "class": "HelloWorld",
        },
        ANOTHER_APP: {
            "module": dependent_module.stem,
            "class": "HelloWorld",
            "dependencies": [APP_NAME],
            "disable": True,
            "pin_app": False,
        },
    }

    async with configured_appdaemon(
        app_cfgs=app_cfgs,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert await ad.app_management.create_app_object(ANOTHER_APP) is not None
        await ad.app_management.start_app(ANOTHER_APP)
        assert_app_running(ad, ANOTHER_APP, "disabled dependent should be manually started")

        stop_order: list[str] = []
        original_stop_app = ad.app_management.stop_app

        async def record_stop(app_name: str, *, delete: bool = False) -> bool:
            stop_order.append(app_name)
            return await original_stop_app(app_name, delete=delete)

        monkeypatch.setattr(ad.app_management, "stop_app", record_stop)
        prerequisite_module.write_text(prerequisite_module.read_text() + "\n# changed\n")
        await ad.app_management.check_app_updates()

        assert stop_order == [ANOTHER_APP, APP_NAME], "dependent must stop before changed prerequisite"
        assert not ad.app_management.is_app_running(ANOTHER_APP), "disabled dependent must not restart automatically"
        assert_app_running(ad, APP_NAME, "enabled prerequisite should restart")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_new_outage_during_start_batch_defers_remaining_starts(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_cfgs = {
        APP_NAME: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        },
        ANOTHER_APP: {
            "module": "hello",
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
            "dependencies": [APP_NAME],
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=True)
        await ad.app_management.check_app_updates(
            plugin_ns=PLUGIN_NS,
            mode=UpdateMode.PLUGIN_FAILED,
        )
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True

        original_initialize_app = ad.app_management.initialize_app

        async def initialize_and_fail_other_plugin(app_name: str) -> None:
            await original_initialize_app(app_name)
            if app_name == APP_NAME:
                ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = False

        monkeypatch.setattr(ad.app_management, "initialize_app", initialize_and_fail_other_plugin)
        await ad.app_management.check_app_updates(
            plugin_ns=PLUGIN_NS,
            mode=UpdateMode.PLUGIN_RESTART,
        )

        assert_app_running(ad, APP_NAME, "first app may complete initialization")
        assert not ad.app_management.is_app_running(ANOTHER_APP), "newly inactive namespace must defer later app"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates()
        assert_app_running(ad, ANOTHER_APP, "deferred start should run on the next eligible pass")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_terminate_does_not_start_deferred_apps(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.app_management.deferred_app_starts.add(APP_NAME)

        await ad.app_management.check_app_updates(mode=UpdateMode.TERMINATE)

        assert APP_NAME not in ad.app_management.objects, "TERMINATE must not recreate a queued app"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failure", ["deleted", "import_error"])
async def test_invalid_source_cannot_restart_from_plugin_snapshot(
    configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path, failure: str,
) -> None:
    source = tmp_path / f"plugin_guard_invalid_{failure}.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    original_source = source.read_text()
    config = tmp_path / "apps.yaml"
    configs = {
        APP_NAME: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        }
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert_app_running(ad, APP_NAME, "app should start before source failure")
        ad.app_management.deferred_app_starts.add(APP_NAME)
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)

        if failure == "deleted":
            source.unlink()
        else:
            source.write_text("this is not valid Python\n")
        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        assert APP_NAME not in ad.app_management.objects, "invalid source must not be reconstructed from cache"
        assert APP_NAME not in ad.app_management.deferred_app_starts, "invalid source must clear pending startup"
        await ad.app_management.check_app_updates()
        assert APP_NAME not in ad.app_management.objects, "ordinary pass must not revive invalid source"

        source.write_text(original_source + "\n# restored\n")
        await ad.app_management.check_app_updates()
        assert_app_running(ad, APP_NAME, "valid Python source update should restore app")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("new_outage", [False, True])
async def test_manually_stopped_later_app_is_not_started_or_deferred(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_outage: bool,
) -> None:
    source = tmp_path / "plugin_guard_manual_stop.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    configs = {
        APP_NAME: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        },
        ANOTHER_APP: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
            "dependencies": [APP_NAME],
        },
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert_app_running(ad, APP_NAME, "prerequisite should initially run")
        assert_app_running(ad, ANOTHER_APP, "dependent should initially run")
        original_initialize = ad.app_management.initialize_app

        async def initialize_and_stop_later(app_name: str) -> None:
            await original_initialize(app_name)
            if app_name == APP_NAME:
                await ad.app_management.stop_app(ANOTHER_APP, delete=False)
                if new_outage:
                    ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)

        monkeypatch.setattr(ad.app_management, "initialize_app", initialize_and_stop_later)
        source.write_text(source.read_text() + "\n# trigger reload\n")
        await ad.app_management.check_app_updates()

        assert not ad.app_management.is_app_running(ANOTHER_APP), "explicit stop must win over startup plan"
        if new_outage:
            assert ANOTHER_APP not in ad.app_management.deferred_app_starts, "deferred tail must omit manually stopped app"
            ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
            await ad.app_management.check_app_updates()
            assert not ad.app_management.is_app_running(ANOTHER_APP), "later pass must preserve explicit stop"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_deferred_dependent_does_not_queue_indirect_prerequisite(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "plugin_guard_deferred_dependency.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    configs = {
        "controller": {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
            "priority": 0,
        },
        APP_NAME: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
            "priority": 1,
        },
        ANOTHER_APP: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
            "dependencies": [APP_NAME],
        },
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert await ad.app_management.stop_app(APP_NAME, delete=False)
        ad.plugins.plugin_objs[PLUGIN_NS] = plugin_entry(active=False)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_FAILED)

        ad.plugins.plugin_objs[PLUGIN_NS]["active"] = True
        configs["controller"]["my_kwarg"] = "edited"
        config.write_text(yaml.safe_dump(configs))
        original_initialize = ad.app_management.initialize_app

        async def initialize_and_fail_other_plugin(app_name: str) -> None:
            await original_initialize(app_name)
            if app_name == "controller":
                ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)

        monkeypatch.setattr(ad.app_management, "initialize_app", initialize_and_fail_other_plugin)
        await ad.app_management.check_app_updates(plugin_ns=PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)

        assert APP_NAME not in ad.app_management.deferred_app_starts, "manual stop must not be queued"
        # Dependency-blocked apps are tracked for coordinated restoration, not scanner retries.
        assert ANOTHER_APP not in ad.app_management.deferred_app_starts
        assert ad.app_management.dependency_stopped_by[ANOTHER_APP] == {APP_NAME}
        assert not ad.app_management.is_app_running(APP_NAME)
        assert not ad.app_management.is_app_running(ANOTHER_APP)
        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        await ad.app_management.check_app_updates(plugin_ns=OTHER_PLUGIN_NS, mode=UpdateMode.PLUGIN_RESTART)
        assert not ad.app_management.is_app_running(APP_NAME)
        assert not ad.app_management.is_app_running(ANOTHER_APP)
        assert (await start_coordinated(ad.app_management, APP_NAME)).status == "succeeded"
        assert_app_running(ad, APP_NAME, "explicit start should restore the prerequisite")
        assert_app_running(ad, ANOTHER_APP, "the blocked dependent should then recover")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_new_app_blocked_by_manual_stop_recovers_after_explicit_start(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
) -> None:
    source = tmp_path / "plugin_guard_new_dependency.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    prerequisite = {"module": source.stem, "class": "HelloWorld"}
    definitions = {APP_NAME: prerequisite}
    config.write_text(yaml.safe_dump(definitions))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**prerequisite, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert await apps.stop_app(APP_NAME)
        mtime = apps.config_filecheck.mtimes[config]
        definitions[ANOTHER_APP] = {
            "module": source.stem,
            "class": "HelloWorld",
            "dependencies": [APP_NAME],
        }
        definitions[ORPHAN_APP] = {**definitions[ANOTHER_APP], "disable": True}
        config.write_text(yaml.safe_dump(definitions))
        os.utime(config, (mtime + 1, mtime + 1))

        await apps.check_app_updates()
        assert not apps.is_app_running(APP_NAME)
        assert not apps.is_app_running(ANOTHER_APP)
        assert apps.get_app_dependency_status(ANOTHER_APP)["blocked_by"] == [
            {"kind": "application", "name": APP_NAME}
        ]
        assert apps.get_lifecycle_impact(APP_NAME, "start")["to_restore"] == [ANOTHER_APP]
        assert (await start_coordinated(apps, APP_NAME)).status == "succeeded"
        assert_app_running(ad, ANOTHER_APP, "newly configured dependent should recover")
        assert not apps.is_app_running(ORPHAN_APP)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("retry_mode", ["ordinary", "plugin_reconnect", "deleted_source"])
async def test_manual_stop_during_interrupted_batch_cancels_deferred_dependents(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_mode: str,
) -> None:
    source = tmp_path / "plugin_guard_cancelled_dependency.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_a = "controller"
    app_b = "bridge"
    app_c = "dependent"
    configs = {
        app_a: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
        },
        app_b: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": PLUGIN_NS,
            "dependencies": [app_a],
        },
        app_c: {
            "module": source.stem,
            "class": "NamespacedHelloWorld",
            "plugin_namespace": OTHER_PLUGIN_NS,
            "dependencies": [app_b],
        },
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(
        app_cfgs=initial,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        for app_name in (app_a, app_b, app_c):
            assert_app_running(ad, app_name, f"{app_name} should initially run")

        original_initialize = ad.app_management.initialize_app

        async def initialize_and_cancel_branch(app_name: str) -> None:
            await original_initialize(app_name)
            if app_name == app_a:
                await ad.app_management.stop_app(app_b, delete=False)
                ad.plugins.plugin_objs[OTHER_PLUGIN_NS] = plugin_entry(active=False)

        monkeypatch.setattr(ad.app_management, "initialize_app", initialize_and_cancel_branch)
        source.write_text(source.read_text() + "\n# trigger reload\n")
        await ad.app_management.check_app_updates()

        assert_app_running(ad, app_a, "first app may complete initialization")
        assert not ad.app_management.is_app_running(app_b)
        assert not ad.app_management.is_app_running(app_c)
        assert not ({app_b, app_c} & ad.app_management.deferred_app_starts), (
            "a newly manual stop must cancel its deferred dependent closure"
        )

        await ad.app_management.check_app_updates(
            plugin_ns=OTHER_PLUGIN_NS,
            mode=UpdateMode.PLUGIN_FAILED,
        )
        assert app_c not in ad.app_management.objects, "PLUGIN_FAILED should delete the cancelled dependent"

        ad.plugins.plugin_objs[OTHER_PLUGIN_NS]["active"] = True
        if retry_mode == "plugin_reconnect":
            await ad.app_management.check_app_updates(
                plugin_ns=OTHER_PLUGIN_NS,
                mode=UpdateMode.PLUGIN_RESTART,
            )
        else:
            await ad.app_management.check_app_updates()

        assert not ad.app_management.is_app_running(app_b), "retry must not re-seed cancelled prerequisite"
        assert not ad.app_management.is_app_running(app_c), "retry must not restart cancelled dependent"

        original_start = ad.app_management.start_app
        start_finished = {app_b: asyncio.Event(), app_c: asyncio.Event()}

        async def start_and_signal(app_name: str, *, expected_config_revision: str | None = None) -> None:
            try:
                await original_start(app_name, expected_config_revision=expected_config_revision)
            finally:
                if app_name in start_finished:
                    start_finished[app_name].set()

        monkeypatch.setattr(ad.app_management, "start_app", start_and_signal)
        for app_name in (app_b, app_c):
            if retry_mode == "deleted_source" and app_name == app_c:
                source.unlink()
                created_apps = []
                initialized_apps = []
                original_create = ad.app_management.create_app_object

                async def create_and_track(name: str):
                    created_apps.append(name)
                    return await original_create(name)

                async def initialize_and_track(name: str) -> None:
                    initialized_apps.append(name)
                    await original_initialize(name)

                monkeypatch.setattr(ad.app_management, "create_app_object", create_and_track)
                monkeypatch.setattr(ad.app_management, "initialize_app", initialize_and_track)

                lock = ad.app_management.check_updates_lock
                await lock.acquire()
                try:
                    await ad.services.call_service(
                        namespace="admin",
                        domain="app",
                        service="start",
                        data={"app": app_name},
                    )
                    await asyncio.sleep(0)
                finally:
                    lock.release()

                async with lock:
                    pass

                assert not source.exists()
                assert app_name not in ad.app_management.objects, "deleted module source must not recreate app before a scan"
                assert app_name not in created_apps, "deleted module source must not instantiate app"
                assert app_name not in initialized_apps, "deleted module source must not initialize app"
                break

            await ad.services.call_service(
                namespace="admin",
                domain="app",
                service="start",
                data={"app": app_name},
            )
            await asyncio.wait_for(start_finished[app_name].wait(), timeout=1)
            assert_app_running(ad, app_name, f"manual app/start should restart {app_name}")
