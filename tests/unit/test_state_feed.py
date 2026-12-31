import asyncio
import itertools
import logging
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.adapi import ADAPI
from appdaemon.plugin_management import PluginBase
from appdaemon.state import State
from appdaemon.state_feed import StateFeed

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


def make_state():
    state = object.__new__(State)
    state.logger = logging.getLogger("test-state-feed")
    state.state = {"default": {}, "admin": {}, "rules": {}}
    state._state_revisions = {}
    state._state_revision = 0
    state._state_feed = StateFeed(state.logger)
    state.app_added_namespaces = set()
    state.AD = MagicMock()
    state.AD.loop = asyncio.get_running_loop()
    state.AD.create_task.side_effect = lambda coroutine, **kwargs: state.AD.loop.create_task(coroutine, name=kwargs.get("name"))
    state.AD.config.namespaces = {}
    state.AD.events.process_event = AsyncMock()
    state.AD.sched.get_now = AsyncMock(return_value=datetime.now(UTC))
    state.AD.plugins.get_plugin_object.return_value = None
    state.AD.tz = UTC
    return state


def subscribe(state):
    invalidations = []
    subscription, snapshot = state._state_feed.subscribe(state.state, invalidations.append)
    return subscription, snapshot, invalidations


def drain(subscription):
    result = []
    while not subscription.queue.empty():
        change, size = subscription.queue.get_nowait()
        subscription.queued_bytes -= size
        result.append(change)
    return result


async def test_snapshot_and_ordered_entity_and_namespace_lifecycle():
    state = make_state()
    state.set_state_simple("default", "sensor.one", {"state": "before", "attributes": {"x": 1}})
    first, snapshot, _ = subscribe(state)
    assert snapshot["state"]["default"]["sensor.one"]["state"] == "before"
    await state.add_namespace("other", "safe", False, name="test")
    state.set_state_simple("other", "sensor.one", {"state": "on", "attributes": {"x": 2}})
    await state.set_state("test", "other", "sensor.one", state="off", attributes={"x": 3})
    await state.remove_entity_simple("other", "sensor.one")
    await state.remove_namespace("other")
    changes = drain(first)
    assert [change["kind"] for change in changes] == ["namespace", "upsert", "upsert", "removed", "namespace_removed"]
    assert [change["revision"] for change in changes] == list(range(snapshot["revision"] + 1, snapshot["revision"] + 6))
    assert changes[2]["value"]["attributes"]["x"] == 3
    assert snapshot["state"]["default"]["sensor.one"]["state"] == "before"
    await asyncio.sleep(0)


async def test_snapshot_at_multiple_subscription_boundaries_and_refresh():
    state = make_state()
    first, first_snapshot, _ = subscribe(state)
    state.set_state_simple("default", "sensor.test", {"state": "live"})
    baseline = state.get_namespace_state_revisions("default")
    state.set_state_simple("default", "sensor.test", {"state": "newer"})
    second, second_snapshot, _ = subscribe(state)
    state.update_namespace_state("default", {"sensor.test": {"state": "stale"}, "sensor.added": {"state": "initial"}}, baseline)
    await state.set_namespace_state("default", {"sensor.replaced": {"state": "replacement"}})
    first_changes, second_changes = drain(first), drain(second)
    assert first_changes[0]["revision"] == first_snapshot["revision"] + 1
    assert second_snapshot["state"]["default"]["sensor.test"]["state"] == "newer"
    assert second_changes[0]["revision"] == second_snapshot["revision"] + 1
    assert [(change["kind"], change.get("entity_id")) for change in second_changes] == [
        ("upsert", "sensor.added"), ("namespace", None)
    ]
    assert second_changes[-1]["value"] == {"sensor.replaced": {"state": "replacement"}}


async def test_overflow_isolated_and_restart_epoch():
    state = make_state()
    slow, snapshot, invalidations = subscribe(state)
    fast, _, fast_invalidations = subscribe(state)
    for number in range(129):
        state.set_state_simple("default", "sensor.test", {"state": number})
        drain(fast)
    assert invalidations == ["state_feed_resync"]
    assert not fast_invalidations
    assert slow not in state._state_feed._subscriptions
    assert StateFeed(state.logger).epoch != snapshot["epoch"]


async def test_byte_limit_invalidates_even_when_queue_has_space():
    state = make_state()
    _, _, invalidations = subscribe(state)
    state.set_state_simple("default", "sensor.large", {"state": "x" * (4 * 1024 * 1024)})
    assert invalidations == ["state_feed_resync"]


async def test_supported_copy_false_behavior_is_unchanged():
    state = make_state()
    state.set_state_simple("default", "sensor.test", {"state": "on", "attributes": {}})
    value = await state.get_state("test", "default", "sensor.test", attribute="all", copy=False)
    assert value is state.state["default"]["sensor.test"]


async def test_sync_and_async_app_api_mutations_are_ordered():
    state = make_state()
    state.AD.state = state
    state.AD.main_thread_id = threading.get_ident()
    state.AD.config.internal_function_timeout = 5
    app = SimpleNamespace(AD=state.AD, name="example", namespace="default", logger=state.logger)
    state.set_state_simple("default", "sensor.test", {"state": "initial", "attributes": {}})
    subscription, snapshot, _ = subscribe(state)
    await asyncio.to_thread(ADAPI.set_state, app, "sensor.test", state="thread", check_existence=False)
    await ADAPI.set_state(app, "sensor.test", state="async", check_existence=False)
    changes = drain(subscription)
    assert [change["value"]["state"] for change in changes] == ["thread", "async"]
    assert [change["revision"] for change in changes] == [snapshot["revision"] + 1, snapshot["revision"] + 2]
    await asyncio.sleep(0)


async def test_failure_copying_change_invalidates_without_affecting_state(caplog):
    class Uncopyable:
        def __deepcopy__(self, memo):
            raise TypeError("cannot copy")

    state = make_state()
    _, _, invalidations = subscribe(state)
    value = {"state": Uncopyable()}
    with caplog.at_level(logging.ERROR):
        state.set_state_simple("default", "sensor.test", value)
    assert state.state["default"]["sensor.test"] is value
    assert invalidations == ["state_feed_resync"]
    assert "State feed could not prepare a change" in caplog.text


async def test_multiple_snapshots_interleaved_with_mutations():
    state = make_state()
    async def writer():
        for number in range(50):
            state.set_state_simple("default", "sensor.test", {"state": number})
            await asyncio.sleep(0)

    async def reader():
        for _ in range(10):
            subscription, snapshot, _ = subscribe(state)
            await asyncio.sleep(0)
            changes = drain(subscription)
            if changes:
                assert changes[0]["revision"] == snapshot["revision"] + 1
            assert all(right["revision"] == left["revision"] + 1 for left, right in itertools.pairwise(changes))
            state._state_feed.unsubscribe(subscription)

    await asyncio.gather(writer(), reader(), reader())


async def test_persistent_namespace_is_in_snapshot_and_replacement(tmp_path):
    state = make_state()
    state.AD.config_dir = tmp_path
    state.namespace_path.mkdir()
    await state.add_persistent_namespace("stored")
    state.set_state_simple("stored", "sensor.test", {"state": "on"})
    subscription, snapshot, _ = subscribe(state)
    assert snapshot["state"]["stored"]["sensor.test"]["state"] == "on"
    await state.set_namespace_state("stored", {"sensor.new": {"state": "off"}})
    assert drain(subscription)[0]["value"] == {"sensor.new": {"state": "off"}}


async def test_partial_persistent_namespace_update_is_published_on_failure():
    class PartialUpdate(dict):
        def update(self, value):
            self["sensor.first"] = value["sensor.first"]
            raise OSError("storage failure")

    state = make_state()
    state.state["stored"] = PartialUpdate()
    state.add_persistent_namespace = AsyncMock()
    subscription, _, _ = subscribe(state)
    with pytest.raises(OSError, match="storage failure"):
        await state.set_namespace_state("stored", {"sensor.first": {"state": "on"}}, persist=True)
    assert drain(subscription)[0]["value"] == {"sensor.first": {"state": "on"}}


async def test_plugin_startup_and_reconnect_publish_namespace_replacement():
    state = make_state()
    state.AD.stopping = False
    state.AD.state = state
    state.AD.plugins.refresh_update_time = AsyncMock()
    state.AD.plugins.plugin_meta = {}
    state.AD.plugins.plugin_objs = {}
    plugin = SimpleNamespace(
        AD=state.AD, name="example", namespace="default", all_namespaces=["default"], first_time=True,
        config=SimpleNamespace(persist_entities=False), logger=state.logger, error=state.logger,
        administrative_disconnect=False,
    )
    state.AD.plugins.plugin_objs["default"] = {"object": plugin, "active": False}
    subscription, _, _ = subscribe(state)
    await PluginBase.notify_plugin_started(plugin, {}, {"sensor.test": {"state": "initial"}})
    changes = drain(subscription)
    assert changes[0]["kind"] == "namespace"
    assert changes[0]["value"]["sensor.test"]["state"] == "initial"
    await PluginBase.notify_plugin_started(plugin, {}, {"sensor.test": {"state": "reconnected"}})
    changes = drain(subscription)
    assert changes[0]["kind"] == "namespace"
    assert changes[0]["value"]["sensor.test"]["state"] == "reconnected"
    await asyncio.sleep(0)


async def test_state_feed_performance_measurement():
    state = make_state()
    count = 10000
    value = {"state": "on", "attributes": {"temperature": 21.5, "battery": 95}}
    start = time.perf_counter()
    for _ in range(count):
        state.set_state_simple("default", "sensor.test", value)
    without_subscribers = time.perf_counter() - start
    subscriber, _, invalidations = subscribe(state)
    start = time.perf_counter()
    for index in range(count):
        state.set_state_simple("default", "sensor.test", value)
        if index % 100 == 99:
            drain(subscriber)
    with_subscriber = time.perf_counter() - start
    print(f"\nstate feed {count} updates: no subscribers {without_subscribers:.4f}s, one subscriber {with_subscriber:.4f}s")
    assert not invalidations


async def test_state_feed_multi_subscriber_workload_measurement():
    state = make_state()
    for number in range(5000):
        state.set_state_simple("default", f"sensor.{number}", {"state": number, "attributes": {"unit": "C"}})
    start = time.perf_counter()
    subscribers = [subscribe(state) for _ in range(5)]
    snapshots = time.perf_counter() - start
    start = time.perf_counter()
    for number in range(5000):
        state.set_state_simple("default", f"sensor.{number}", {"state": number + 1, "attributes": {"unit": "C"}})
        if number % 100 == 99:
            for subscription, _, _ in subscribers:
                drain(subscription)
    updates = time.perf_counter() - start
    print(f"\nstate feed 5000 entities: five snapshots {snapshots:.4f}s; 5000 updates to five subscribers {updates:.4f}s")
    assert all(not invalidations for _, _, invalidations in subscribers)
