"""Runtime statistics lifecycle tests using isolated AppDaemon instances."""

import asyncio
import itertools
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from appdaemon.adapi import ADAPI
from appdaemon.appdaemon import AppDaemon
from appdaemon.auth import AuthManager
from appdaemon.dependency_manager import DependencyManager
from appdaemon.exceptions import ServiceException
from appdaemon.extensions import ExtensionRecord
from appdaemon.http import HTTP
from appdaemon.models.config import MainConfig
from appdaemon.models.config.appdaemon import AppDaemonConfig, AuthConfig
from appdaemon.runtime_activity import CALLBACK_COMPLETIONS, CALLBACK_DISPATCHES, EVENTS, SERVICES, STATE_CHANGES, STATE_EVENTS, STATE_UPDATES
from appdaemon.storage import Storage

pytestmark = [pytest.mark.ci, pytest.mark.functional, pytest.mark.asyncio]


@asynccontextmanager
async def isolated_ad(tmp_path, logging_obj, *, auth_config=None, **options):
    app_dir = tmp_path / "apps"
    app_dir.mkdir(exist_ok=True)
    config = AppDaemonConfig.model_validate({
        "config_dir": tmp_path,
        "config_file": tmp_path / "appdaemon.yaml",
        "app_dir": app_dir,
        "latitude": 40.7,
        "longitude": -74.0,
        "elevation": 0,
        "time_zone": "America/New_York",
        "disable_apps": True,
        "admin_delay": 0.05,
        **options,
    })
    ad = AppDaemon(logging_obj, asyncio.get_running_loop(), config, auth_config=auth_config)
    if ad.apps_enabled:
        ad.app_management.dependency_manager = DependencyManager(python_files=[], config_files=[])
    await ad.initialize()
    try:
        yield ad
    finally:
        await ad.stop()


async def wait_until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


def register_http(ad, **options):
    model = MainConfig.model_validate({
        "appdaemon": ad.config,
        "http": {"url": "http://127.0.0.1:0", "transport": "ws"},
        **options,
    })
    http = HTTP(ad, model)
    ad.register_http(http)
    return http


def install_test_extension(ad):
    entry_point = MagicMock()
    entry_point.load.return_value = object()
    ad.extensions.records["test_admin"] = ExtensionRecord(
        id="test_admin", name="Test Admin", version="1", status="discovered", entry_point=entry_point
    )


@pytest.mark.parametrize("disable_apps", [True, False])
async def test_headless_collector_updates_existing_sensors(tmp_path: Path, logging_obj, disable_apps):
    async with isolated_ad(tmp_path, logging_obj, disable_apps=disable_apps) as ad:
        ad.threading.get_callback_update = AsyncMock(wraps=ad.threading.get_callback_update)
        ad.threading.get_q_update = AsyncMock(wraps=ad.threading.get_q_update)
        ad.start()
        await wait_until(lambda: ad.threading.get_callback_update.await_count >= 1)
        ad.threading.current_callbacks_fired += 2
        ad.threading.current_callbacks_executed += 1
        await wait_until(lambda: ad.threading.get_callback_update.await_count >= 2)
        assert ad.http is None
        sensors = ad.state.state["admin"]
        assert sensors["sensor.callbacks_average_fired"]["state"] > 0
        assert sensors["sensor.callbacks_average_executed"]["state"] > 0
        assert ad.threading.get_q_update.await_count >= 2
        if disable_apps:
            assert "thread.thread-0" in sensors
        else:
            assert sensors["sensor.total_apps"]["state"] == 0
        task = ad.admin_loop.task
        assert task is not None
    assert task.done()


@pytest.mark.parametrize("enabled", [True, False])
async def test_real_callback_updates_headless_averages(tmp_path, logging_obj, monkeypatch, enabled):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    (app_dir / "runtime_statistics_test_app.py").write_text(
        "from appdaemon.adapi import ADAPI\n"
        "class StatisticsApp(ADAPI):\n"
        "    async def initialize(self):\n"
        "        self.calls = 0\n"
        "        await self.run_in(self.callback, 0.1)\n"
        "        await self.run_in(self.callback, 0.1, __silent=True)\n"
        "    async def callback(self, kwargs):\n"
        "        self.calls += 1\n",
        encoding="utf-8",
    )
    (app_dir / "apps.yaml").write_text(
        "statistics_app:\n  module: runtime_statistics_test_app\n  class: StatisticsApp\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(app_dir))
    async with isolated_ad(
        tmp_path, logging_obj, disable_apps=False, stats_update="realtime" if enabled else "none"
    ) as ad:
        ad.start()
        await wait_until(lambda: ad.state.state["admin"].get("sensor.callbacks_total_executed", {}).get("state", 0) > 0)
        await wait_until(lambda: ad.app_management.get_app("statistics_app").calls == 2)
        sensors = ad.state.state["admin"]
        assert sensors["sensor.callbacks_total_fired"]["state"] == 1
        assert sensors["sensor.callbacks_total_executed"]["state"] == 1
        if enabled:
            await wait_until(lambda: sensors["sensor.callbacks_average_executed"]["state"] > 0)
            await wait_until(lambda: sensors["sensor.activity_callback_completions_per_second"]["state"] > 0)
            await wait_until(lambda: sensors["sensor.activity_callback_completions_total"]["state"] == 1)
            assert sensors["sensor.callbacks_average_fired"]["state"] > 0
            assert sensors["sensor.activity_callback_dispatches_total"]["state"] == 1
            assert sensors["sensor.activity_callback_completions_total"]["state"] == 1
            assert sensors["sensor.activity_callback_completions_total"]["attributes"]["unit_of_measurement"] == "occurrences"
        else:
            for name in ("dispatches", "completions"):
                assert sensors[f"sensor.activity_callback_{name}_total"]["state"] is None
                assert sensors[f"sensor.activity_callback_{name}_total"]["attributes"]["collection_status"] == "disabled"
        totals = ad.activity.snapshot()[0]
        assert totals[CALLBACK_DISPATCHES] == totals[CALLBACK_COMPLETIONS] == int(enabled)


async def test_real_state_event_and_service_activity(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        before = ad.activity.snapshot()[0]
        await ad.state.add_entity("default", "sensor.example", "off", {"x": 0})
        await ad.state.set_state("test", "default", "sensor.example", state="on")
        await ad.state.set_state("test", "default", "sensor.example", attributes={"x": 1})
        await ad.state.set_state("test", "default", "sensor.example", attributes={"x": 1})
        await asyncio.sleep(0)
        plugin_update = {
            "event_type": "state_changed",
            "data": {
                "entity_id": "sensor.example",
                "old_state": {"state": "on", "attributes": {"x": 1}},
                "new_state": {"state": "off", "attributes": {"x": 2}},
            },
        }
        await ad.events.process_event("default", plugin_update)
        await ad.events.process_event("default", plugin_update)
        await ad.events.process_event("default", {"event_type": "user_event", "data": {}})
        await ad.events.process_event("default", {"event_type": "__AD_INTERNAL", "data": {}})
        await ad.events.process_event("default", {"event_type": "plugin_started", "data": {}})
        await ad.events.process_event("admin", {"event_type": "user_event", "data": {}})
        await ad.state.set_namespace_state("default", {"sensor.replaced": {"state": "off", "attributes": {}}})
        ad.state.update_namespace_state("default", {"sensor.replaced": {"state": "on", "attributes": {}}})
        await ad.state.remove_entity_simple("default", "sensor.replaced")
        await asyncio.sleep(0)

        async def service(namespace, domain, name, data):
            if name == "fail":
                raise RuntimeError("expected service failure")
            return "ok"

        def sync_service(namespace, domain, name, data):
            return "sync"

        ad.services.register_service("default", "activity_test", "ok", service, silent=True)
        ad.services.register_service("default", "activity_test", "fail", service, silent=True)
        ad.services.register_service("default", "activity_test", "sync", sync_service, silent=True)
        assert await ad.services.call_service("default", "activity_test", "ok") == "ok"
        assert await ad.services.call_service("default", "activity_test", "fail") is None
        assert await ad.services.call_service("default", "activity_test", "sync") == "sync"
        with pytest.raises(ServiceException):
            await ad.services.call_service("default", "activity_test", "missing")

        after = ad.activity.snapshot()[0]
        assert after[STATE_CHANGES] - before[STATE_CHANGES] == 2
        assert after[STATE_UPDATES] - before[STATE_UPDATES] == 3
        assert after[EVENTS] - before[EVENTS] == 1
        assert after[SERVICES] - before[SERVICES] == 3


async def test_local_replays_preserve_event_wrapper_signature(tmp_path, logging_obj, monkeypatch):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        await ad.state.add_entity("default", "sensor.wrapped", "off")
        original = ad.events.process_event
        replayed = asyncio.Event()

        async def wrapper(namespace, data):
            await original(namespace, data)
            replayed.set()

        monkeypatch.setattr(ad.events, "process_event", wrapper)
        before = ad.activity.snapshot()[0]
        await ad.state.set_state("test", "default", "sensor.wrapped", state="on")
        await asyncio.wait_for(replayed.wait(), 1)
        after = ad.activity.snapshot()[0]
        assert after[STATE_CHANGES] - before[STATE_CHANGES] == 1
        assert after[STATE_UPDATES] - before[STATE_UPDATES] == 1


async def test_publication_does_not_create_activity(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        await wait_until(lambda: ad.state.state["admin"]["sensor.activity_events_total"]["state"] is not None)
        before = ad.activity.snapshot()[0]
        await asyncio.sleep(0.2)
        after = ad.activity.snapshot()[0]
        assert after == before


async def test_state_event_metrics_count_stream_eligible_events_without_clients(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        before = ad.activity.snapshot()[0][STATE_EVENTS]
        created = {
            "event_type": "state_changed",
            "data": {"entity_id": "sensor.metric", "old_state": None, "new_state": {"state": "on"}},
        }
        await ad.events.process_event("default", created)
        metadata = {
            "event_type": "state_changed",
            "data": {
                "entity_id": "sensor.metric",
                "old_state": {"state": "on", "last_updated": "old"},
                "new_state": {"state": "on", "last_updated": "new"},
            },
        }
        await ad.events.process_event("default", metadata)
        unchanged = {
            "event_type": "state_changed",
            "data": {"entity_id": "sensor.metric", "old_state": {"state": "on"}, "new_state": {"state": "on"}},
        }
        await ad.events.process_event("default", unchanged)
        await ad.events.process_event("admin", created)
        await ad.events.process_event("default", {
            "event_type": "state_changed",
            "data": {"entity_id": "sensor.metric", "old_state": {"state": "on"}, "new_state": None},
        })
        expected = before + 3
        assert ad.activity.snapshot()[0][STATE_EVENTS] == expected
        await wait_until(lambda: ad.state.state["admin"]["sensor.activity_state_events_total"]["state"] == expected)
        await asyncio.sleep(0.15)
        assert ad.activity.snapshot()[0][STATE_EVENTS] == expected
        assert ad.state.state["admin"]["sensor.activity_state_events_per_second"]["state"] is not None


async def test_event_classification_includes_plugins_and_excludes_bookkeeping(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        before = ad.activity.snapshot()[0][EVENTS]
        for event_type in (
            "appd_started", "appd_stopped", "plugin_started", "plugin_stopped",
            "service_registered", "service_deregistered", "__AD_INTERNAL",
        ):
            await ad.events.process_event("default", {"event_type": event_type, "data": {}})
        await ad.events.process_event("admin", {"event_type": "normal_event", "data": {}})
        await ad.events.process_event("default", {"event_type": "call_service", "data": {}})
        await ad.events.process_event("plugin_namespace", {"event_type": "plugin_event", "data": {}})
        assert ad.activity.snapshot()[0][EVENTS] - before == 2


async def test_sync_and_async_app_mutations_are_counted_once(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        await ad.state.add_entity("default", "sensor.concurrent", "initial")
        before = ad.activity.snapshot()[0]
        app = SimpleNamespace(AD=ad, name="test", namespace="default", logger=ad.logger)
        await asyncio.gather(
            *(asyncio.to_thread(ADAPI.set_state, app, "sensor.concurrent", state=f"thread-{i}", check_existence=False) for i in range(4)),
            *(ADAPI.set_state(app, "sensor.concurrent", state=f"async-{i}", check_existence=False) for i in range(4)),
        )
        await asyncio.sleep(0)
        after = ad.activity.snapshot()[0]
        assert after[STATE_UPDATES] - before[STATE_UPDATES] == 8
        assert after[STATE_CHANGES] - before[STATE_CHANGES] == 8


async def test_plugin_echo_of_set_state_is_not_double_counted(tmp_path, logging_obj, monkeypatch):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        await ad.state.add_entity("default", "sensor.plugin", "off", {"x": 1})
        before = ad.activity.snapshot()[0]
        event = {
            "event_type": "state_changed",
            "data": {
                "entity_id": "sensor.plugin",
                "old_state": {"state": "off", "attributes": {"x": 1}},
                "new_state": {"state": "on", "attributes": {"x": 1}},
            },
        }

        async def set_plugin_state(namespace, entity_id, state, attributes):
            await ad.events.process_event(namespace, event)
            return {"state": state, "attributes": attributes}

        plugin = SimpleNamespace(set_plugin_state=set_plugin_state)
        monkeypatch.setattr(ad.plugins, "get_plugin_object", lambda namespace: plugin if namespace == "default" else None)
        await ad.state.set_state("test", "default", "sensor.plugin", state="on")
        await ad.events.process_event("default", event)
        after = ad.activity.snapshot()[0]
        assert after[STATE_UPDATES] - before[STATE_UPDATES] == 1
        assert after[STATE_CHANGES] - before[STATE_CHANGES] == 1


@pytest.mark.parametrize("legacy", ["admin", "old_admin"])
async def test_legacy_admin_keeps_sampling_and_serves_ui(tmp_path, logging_obj, legacy):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        http = register_http(ad, **{legacy: {}})
        ad.threading.get_callback_update = AsyncMock(wraps=ad.threading.get_callback_update)
        ad.start()
        await wait_until(lambda: http.runner is not None and bool(http.runner.addresses))
        await wait_until(lambda: ad.threading.get_callback_update.await_count >= 2)
        address = http.runner.addresses[0]
        async with aiohttp.ClientSession() as client, client.get(f"http://127.0.0.1:{address[1]}/") as response:
            assert response.status == 200
        assert http.admin_obj is not None


async def test_extension_and_multiple_uis_do_not_duplicate_collectors(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj, admin_delay=0.12) as ad:
        http = register_http(ad, admin={}, old_admin={}, hadashboard={"config_dir": str(tmp_path)})
        install_test_extension(ad)
        sample_times = []
        original = ad.threading.get_callback_update

        async def sample():
            sample_times.append(asyncio.get_running_loop().time())
            await original()

        ad.threading.get_callback_update = sample
        ad.start()
        await wait_until(lambda: len(sample_times) >= 3)
        assert ad.extensions.records["test_admin"].status == "active"
        assert http.admin_obj is not None
        assert http.dashboard_obj is not None
        assert all(b - a >= 0.1 for a, b in itertools.pairwise(sample_times))
        task = ad.admin_loop.task
        ad.admin_loop.start()
        ad.register_http(http)
        assert ad.admin_loop.task is task
        assert sum(t.get_name() == "admin loop" for t in asyncio.all_tasks()) == 1


@pytest.mark.parametrize(
    ("core", "admin", "old_admin", "enabled"),
    [
        ("none", {}, None, False),
        ("realtime", {"stats_update": "none"}, None, False),
        ("realtime", {}, {"stats_update": "none"}, False),
        ("realtime", {"stats_update": "none"}, {}, True),
    ],
)
async def test_explicit_disable_and_legacy_precedence(tmp_path, logging_obj, core, admin, old_admin, enabled):
    async with isolated_ad(tmp_path, logging_obj, stats_update=core) as ad:
        options = {"admin": admin}
        if old_admin is not None:
            options["old_admin"] = old_admin
        register_http(ad, **options)
        ad.threading.get_callback_update = AsyncMock(wraps=ad.threading.get_callback_update)
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        if enabled:
            await wait_until(lambda: ad.threading.get_callback_update.await_count >= 2)
        else:
            await asyncio.sleep(0.15)
            assert ad.admin_loop.task is None
            ad.threading.get_callback_update.assert_not_awaited()
            assert ad.state.state["admin"]["sensor.callbacks_average_fired"]["last_changed"] == "never"


async def test_core_disable_works_without_http(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj, stats_update="none", utility_delay=0.05) as ad:
        ad.start()
        await wait_until(lambda: ad.utility.startup_complete)
        await asyncio.sleep(0.15)
        assert ad.http is None and ad.admin_loop.task is None
        sensors = ad.state.state["admin"]
        assert sensors["sensor.callbacks_average_fired"]["last_changed"] == "never"
        assert sensors["sensor.appdaemon_uptime"]["last_changed"] != "never"
        await ad.state.add_entity("default", "sensor.disabled", "off")
        await ad.state.set_state("test", "default", "sensor.disabled", state="on")
        assert ad.activity.snapshot()[0][STATE_UPDATES] == 0
        assert sensors["sensor.activity_state_updates_per_second"]["state"] is None
        assert sensors["sensor.activity_state_updates_per_second"]["attributes"]["collection_status"] == "disabled"
        for metric in ("callback_dispatches", "callback_completions"):
            sensor = sensors[f"sensor.activity_{metric}_total"]
            assert sensor["state"] is None
            assert sensor["attributes"]["collection_status"] == "disabled"


async def test_first_sample_uses_initialized_simulated_scheduler_time(tmp_path, logging_obj):
    async with isolated_ad(
        tmp_path, logging_obj, timewarp=2, starttime="2020-01-01T00:00:00-05:00"
    ) as ad:
        ad.start()
        await wait_until(lambda: bool(ad.threading.last_callbacks))
        assert ad.threading.last_callbacks[0]["ts"].year == 2020


async def test_activity_window_uses_monotonic_time_during_simulation(tmp_path, logging_obj):
    async with isolated_ad(
        tmp_path, logging_obj, timewarp=2, starttime="2020-01-01T00:00:00-05:00"
    ) as ad:
        now = [1_000_000_000]
        ad.activity.clock = lambda: now[0]
        ad.start()
        await wait_until(lambda: ad.state.state["admin"].get("sensor.activity_events_per_second", {}).get("attributes", {}).get("last_sampled") is not None)
        assert ad.state.state["admin"]["sensor.activity_events_per_second"]["state"] is None
        await ad.events.process_event("default", {"event_type": "simulation_probe", "data": {}})
        now[0] += 1_000_000_000
        await wait_until(lambda: ad.state.state["admin"]["sensor.activity_events_per_second"]["state"] == 1)
        assert ad.state.state["admin"]["sensor.activity_events_per_second"]["attributes"]["window_seconds"] == 1


async def test_restart_creates_a_fresh_collector(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as first:
        first.start()
        await wait_until(lambda: len(first.threading.last_callbacks) >= 2)
        first.threading.current_callbacks_fired += 4
        await wait_until(lambda: first.state.state["admin"]["sensor.callbacks_average_fired"]["state"] > 0)
        await first.events.process_event("default", {"event_type": "restart_probe", "data": {}})
        await wait_until(lambda: first.state.state["admin"]["sensor.activity_events_total"]["state"] == 1)
        old_task = first.admin_loop.task
    assert old_task is not None and old_task.done()
    async with isolated_ad(tmp_path, logging_obj) as second:
        second.start()
        await wait_until(lambda: len(second.threading.last_callbacks) >= 2)
        assert second.admin_loop.task is not old_task
        assert second.state.state["admin"]["sensor.callbacks_total_fired"]["state"] == 0
        assert second.state.state["admin"]["sensor.callbacks_average_fired"]["state"] == 0
        assert second.state.state["admin"]["sensor.activity_events_total"]["state"] == 0
        assert second.state.state["admin"]["sensor.activity_callback_dispatches_total"]["state"] == 0
        assert second.state.state["admin"]["sensor.activity_callback_completions_total"]["state"] == 0


async def test_reenable_after_disabled_restart_starts_fresh(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj, stats_update="none") as disabled:
        disabled.start()
        await wait_until(lambda: disabled.utility.startup_complete)
        await disabled.events.process_event("default", {"event_type": "disabled_event", "data": {}})
        assert disabled.activity.snapshot()[0][EVENTS] == 0
    async with isolated_ad(tmp_path, logging_obj) as enabled:
        enabled.start()
        await wait_until(lambda: enabled.state.state["admin"].get("sensor.activity_events_total", {}).get("state") == 0)
        await enabled.events.process_event("default", {"event_type": "enabled_event", "data": {}})
        await wait_until(lambda: enabled.state.state["admin"]["sensor.activity_events_total"]["state"] == 1)


async def test_shutdown_cancels_active_collection(tmp_path, logging_obj):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        samples = 0

        async def blocked_sample():
            nonlocal samples
            samples += 1
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        ad.threading.get_callback_update = blocked_sample
        ad.start()
        async with asyncio.timeout(5):
            await entered.wait()
            await asyncio.sleep(0.15)
            assert samples == 1
            await ad.stop()
        assert cancelled.is_set()
        assert ad.admin_loop.task is not None and ad.admin_loop.task.done()


async def test_collector_failure_is_logged(tmp_path, logging_obj, caplog):
    async with isolated_ad(tmp_path, logging_obj) as ad:
        async def fail_sample():
            raise RuntimeError("sampling failed")

        ad.threading.get_callback_update = fail_sample
        ad.start()
        await wait_until(lambda: ad.admin_loop.task is not None and ad.admin_loop.task.done())
        await wait_until(lambda: "Statistics collection stopped unexpectedly" in caplog.text)
        assert ad.state.state["admin"]["sensor.activity_events_per_second"]["attributes"]["collection_status"] == "unavailable"
        assert ad.state.state["admin"]["sensor.activity_callback_dispatches_total"]["attributes"]["collection_status"] == "unavailable"
        assert ad.state.state["admin"]["sensor.activity_callback_completions_total"]["attributes"]["collection_status"] == "unavailable"


async def test_managed_ordered_feed_without_rest(tmp_path, logging_obj, monkeypatch):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    (app_dir / "feed_activity_test_app.py").write_text(
        "from appdaemon.adapi import ADAPI\n"
        "class FeedApp(ADAPI):\n"
        "    async def initialize(self):\n"
        "        await self.listen_event(self.callback, 'feed_callback')\n"
        "    async def callback(self, event_name, event_data, **kwargs):\n"
        "        pass\n",
        encoding="utf-8",
    )
    (app_dir / "apps.yaml").write_text(
        "feed_app:\n  module: feed_activity_test_app\n  class: FeedApp\n", encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(app_dir))
    storage = Storage(tmp_path)
    auth = AuthManager(storage, runtime_lifecycle=False)
    await storage.initialize()
    await auth.initialize()
    try:
        await auth.bootstrap_administrator("admin", "first long password")
    finally:
        await auth.dispose()
        await storage.dispose()
    auth_config = AuthConfig(mode="managed")
    async with isolated_ad(tmp_path, logging_obj, auth_config=auth_config, disable_apps=False) as ad:
        await ad.auth.create_user("reader", "Reader")
        await ad.auth.create_group("readers", "Readers")
        user = await ad.auth.get_user("reader")
        group = await ad.auth.get_group("readers")
        await ad.auth.assign_group_capability(group["id"], "state.read")
        await ad.auth.add_user_to_group(user["id"], group["id"])
        _, token = await ad.auth.create_access_token(user["id"], "reader", capabilities={"state.read"})
        http = register_http(ad, auth={"mode": "managed"})
        install_test_extension(ad)
        ad.start()
        await wait_until(lambda: http.runner is not None and bool(http.runner.addresses))
        await wait_until(lambda: ad.extensions.records["test_admin"].status == "active")
        await wait_until(lambda: len(ad.threading.last_callbacks) >= 2)
        await ad.utility.app_update_event.wait()
        assert http.admin is None and http.old_admin is None and http.api is None
        base = f"http://127.0.0.1:{http.runner.addresses[0][1]}"
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{base}/api/appdaemon/state", headers={"Authorization": f"Bearer {token}"}) as response:
                assert response.status == 404
            async with client.ws_connect(f"{base}/stream") as ws:
                await ws.send_json({"request_type": "hello", "request_id": "hello", "data": {"client_name": "test", "token": token}})
                assert (await ws.receive_json(timeout=5))["response_success"]
                await ws.send_json({"request_type": "listen_state_feed", "request_id": "feed", "data": {}})
                snapshot = await ws.receive_json(timeout=5)
                assert snapshot["response_success"]
                assert "sensor.callbacks_average_fired" in snapshot["data"]["state"]["admin"]
                for metric in ("state_changes", "state_updates", "events", "service_calls"):
                    assert f"sensor.activity_{metric}_total" in snapshot["data"]["state"]["admin"]
                    assert f"sensor.activity_{metric}_per_second" in snapshot["data"]["state"]["admin"]
                for metric in ("callback_dispatches", "callback_completions"):
                    assert f"sensor.activity_{metric}_total" in snapshot["data"]["state"]["admin"]
                    assert f"sensor.activity_{metric}_per_second" in snapshot["data"]["state"]["admin"]
                revision = snapshot["data"]["revision"]
                sensor = snapshot["data"]["state"]["admin"]["sensor.activity_state_updates_per_second"]
                assert sensor["attributes"]["unit_of_measurement"] == "occurrences/s"
                assert sensor["attributes"]["target_window_seconds"] == 10
                assert sensor["attributes"]["collection_status"] in {"warming_up", "collecting"}
                assert sensor["attributes"]["last_sampled"] is not None
                async with client.ws_connect(f"{base}/stream") as second:
                    await second.send_json({"request_type": "hello", "request_id": "hello2", "data": {"client_name": "second", "token": token}})
                    assert (await second.receive_json(timeout=5))["response_success"]
                    await second.send_json({"request_type": "listen_state_feed", "request_id": "feed2", "data": {}})
                    assert (await second.receive_json(timeout=5))["response_success"]
                    before_totals, before_counts, _ = ad.activity.snapshot()
                    before_events = before_totals[EVENTS]
                    await ad.events.process_event("default", {"event_type": "stream_test_event", "data": {}})
                    after_totals, after_counts, _ = ad.activity.snapshot()
                    assert after_totals[EVENTS] == before_events + 1
                    assert after_counts[EVENTS] == before_counts[EVENTS] + 1
                await ad.state.add_entity("default", "sensor.probe", "off")
                await ad.state.set_state("test", "default", "sensor.probe", state="on")
                seen = set()
                async with asyncio.timeout(5):
                    while len(seen) < 3:
                        update = await ws.receive_json()
                        assert update["response_type"] == "state_feed_update"
                        change = update["data"]
                        assert change["revision"] == revision + 1
                        revision = change["revision"]
                        if change.get("entity_id") == "sensor.activity_state_updates_total" and change["value"]["state"] == 1:
                            assert change["value"]["attributes"]["window_seconds"] > 0
                            assert change["value"]["attributes"]["partial_window"] is True
                            seen.add("total")
                        if change.get("entity_id") == "sensor.activity_state_updates_per_second" and change["value"]["state"] > 0:
                            seen.add("rate")
                        if change.get("entity_id") == "sensor.activity_events_total" and change["value"]["state"] == before_events + 1:
                            seen.add("event")
                await ad.events.process_event("default", {"event_type": "feed_callback", "data": {}})
                callback_sensors = set()
                async with asyncio.timeout(5):
                    while len(callback_sensors) < 4:
                        update = await ws.receive_json()
                        assert update["response_type"] == "state_feed_update"
                        change = update["data"]
                        assert change["revision"] == revision + 1
                        revision = change["revision"]
                        for metric in ("dispatches", "completions"):
                            for suffix in ("total", "per_second"):
                                entity = f"sensor.activity_callback_{metric}_{suffix}"
                                value = (change.get("value") or {}).get("state")
                                if change.get("entity_id") == entity and value is not None and (
                                    value == 1 if suffix == "total" else value > 0
                                ):
                                    callback_sensors.add(entity)
