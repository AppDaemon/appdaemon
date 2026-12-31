"""Tests for the HassPlugin startup sequence."""

import asyncio
import json
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientResponseError
from appdaemon.adapi import ADAPI
from appdaemon.models.config.plugin import HASSConfig
from appdaemon.plugin_management import PluginBase
from appdaemon.plugins.hass.exceptions import HassConnectionError
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.state import State
from pydantic import ValidationError
from yarl import URL

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def test_hass_websocket_message_size_defaults_to_unlimited():
    config = HASSConfig(type="hass", name="HASS", token="test")

    assert config.ws_max_msg_size == 0


def test_hass_websocket_message_size_rejects_negative_values():
    with pytest.raises(ValidationError):
        HASSConfig(type="hass", name="HASS", token="test", ws_max_msg_size=-1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_ready", "expected"),
    [
        (False, ["ready", "services", "started"]),
        (True, ["services", "started"]),
    ],
)
async def test_services_refreshed_after_home_assistant_started(is_ready: bool, expected: list[str]):
    """Service synchronization finishes before applications are notified."""
    calls = []
    plugin = MagicMock()
    plugin.first_time = True
    plugin.is_ready = is_ready
    plugin.config.enable_started_event = True
    plugin.websocket_send_json = AsyncMock(return_value={"success": True, "ad_duration": 0})
    plugin.wait_for_conditions = AsyncMock()
    plugin.ready_event.wait = AsyncMock(side_effect=lambda: calls.append("ready"))
    async def get_services():
        calls.append("services")
        return {}

    plugin.get_hass_services = AsyncMock(side_effect=get_services)
    plugin.get_hass_config = AsyncMock(return_value={})
    plugin.get_complete_state = AsyncMock(return_value={})
    plugin.notify_plugin_started = AsyncMock(side_effect=lambda **_: calls.append("started"))

    await HassPlugin.__post_auth__(plugin)

    assert calls == expected


@pytest.mark.asyncio
async def test_failed_service_synchronization_does_not_start_plugin():
    plugin = MagicMock()
    plugin.first_time = True
    plugin.is_ready = True
    plugin.config.enable_started_event = True
    plugin.websocket_send_json = AsyncMock(return_value={"success": True, "ad_duration": 0})
    plugin.wait_for_conditions = AsyncMock()
    plugin.get_hass_config = AsyncMock(return_value={})
    plugin.get_complete_state = AsyncMock(return_value={})
    plugin.get_hass_services = AsyncMock(return_value=None)
    plugin.notify_plugin_started = AsyncMock()
    plugin.ws.close = AsyncMock()

    await HassPlugin.__post_auth__(plugin)

    plugin.notify_plugin_started.assert_not_awaited()
    plugin.ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_configuration_synchronization_does_not_start_plugin():
    plugin = MagicMock()
    plugin.first_time = True
    plugin.is_ready = True
    plugin.config.enable_started_event = True
    plugin.websocket_send_json = AsyncMock(return_value={"success": True, "ad_duration": 0})
    plugin.wait_for_conditions = AsyncMock()
    plugin.get_hass_config = AsyncMock(return_value=None)
    plugin.get_complete_state = AsyncMock()
    plugin.notify_plugin_started = AsyncMock()
    plugin.ws.close = AsyncMock()

    await HassPlugin.__post_auth__(plugin)

    plugin.get_complete_state.assert_not_awaited()
    plugin.notify_plugin_started.assert_not_awaited()
    plugin.ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_hass_maintenance_task_propagates_cancellation():
    plugin = MagicMock()
    plugin.AD.stopping = False
    plugin.AD.utility.sleep = AsyncMock()
    entered = asyncio.Event()

    async def maintenance():
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(HassPlugin.looped_coro(plugin, maintenance, 60))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    plugin.AD.utility.sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_none_complete_state_closes_websocket_without_starting_plugin():
    plugin = MagicMock()
    plugin.first_time = True
    plugin.is_ready = True
    plugin.config.enable_started_event = True
    plugin.websocket_send_json = AsyncMock(return_value={"success": True, "ad_duration": 0})
    plugin.wait_for_conditions = AsyncMock()
    plugin.get_hass_config = AsyncMock(return_value={})
    plugin.get_complete_state = AsyncMock(return_value=None)
    plugin.notify_plugin_started = AsyncMock()
    plugin.ws.close = AsyncMock()

    await HassPlugin.__post_auth__(plugin)

    plugin.notify_plugin_started.assert_not_awaited()
    plugin.ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_set_namespace_state_rejects_none():
    state = object.__new__(State)
    state.logger = MagicMock()
    state.state = {"default": {}}
    state.state["default"] = {"light.test": {"state": "on"}}

    await state.set_namespace_state("default", None)

    assert state.state["default"] == {"light.test": {"state": "on"}}


@pytest.mark.asyncio
async def test_set_state_does_not_cache_home_assistant_state_metadata():
    state = object.__new__(State)
    state.logger = MagicMock()
    state.state = {
        "default": {
            "sensor.test": {
                "entity_id": "sensor.test",
                "state": "old",
                "attributes": {},
            }
        }
    }
    state._state_revision = 0
    state._state_revisions = {"default": {}}
    state.AD = MagicMock()
    state.AD.tz = UTC
    state.AD.sched.get_now = AsyncMock(return_value=datetime.now(UTC))
    state.AD.plugins.get_plugin_object.return_value.set_plugin_state = AsyncMock(
        return_value={
            "entity_id": "sensor.test",
            "state": "a",
            "attributes": {"x": 1},
            "last_changed": "2026-12-18T00:00:00+00:00",
            "last_updated": "2026-12-18T00:00:00+00:00",
            "last_reported": "2026-12-18T00:00:00+00:00",
            "context": {"id": "123", "parent_id": None, "user_id": None},
        }
    )

    cached = await state.set_state("test", "default", "sensor.test", state="a", attributes={"x": 1})

    assert cached["attributes"] == {"x": 1}
    assert state.state["default"]["sensor.test"]["attributes"] == {"x": 1}


def make_hass_state_context(existing):
    ad = MagicMock()
    ad.loop = asyncio.get_running_loop()
    ad.create_task.side_effect = lambda coroutine, **kwargs: ad.loop.create_task(coroutine, name=kwargs.get("name"))
    ad.main_thread_id = threading.get_ident()
    ad.tz = UTC
    ad.config.internal_function_timeout = 5
    ad.sched.get_now = AsyncMock(return_value=datetime.now(UTC))
    ad.events.process_event = AsyncMock()

    plugin = object.__new__(HassPlugin)
    PluginBase.__init__(plugin, ad, "hass", SimpleNamespace(namespace="default", ha_url=URL("http://homeassistant")))
    plugin.logger = MagicMock()
    plugin.error = MagicMock()
    plugin.config = SimpleNamespace(namespace="default", ha_url=URL("http://homeassistant"))
    plugin.connect_event = asyncio.Event()
    plugin.connect_event.set()
    plugin.update_perf = MagicMock()
    plugin.session = MagicMock()
    response = MagicMock()
    plugin.session.post.return_value.__aenter__.return_value = response
    response.url = URL("http://homeassistant/api/states/sensor.test")
    response.content_length = 0
    response.content_type = "application/json"
    response.read = AsyncMock(return_value=b"{}")
    response.method = "POST"

    state = object.__new__(State)
    state.AD = ad
    state.logger = MagicMock()
    state.state = {"default": {}}
    if existing:
        state.state["default"]["sensor.test"] = {"state": "old", "attributes": {}}
    state._state_revision = 0
    state._state_revisions = {"default": {}}
    ad.state = state
    ad.plugins.get_plugin_object.return_value = plugin
    app = SimpleNamespace(AD=ad, name="test", namespace="default")
    return app, plugin, response, state


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("sync_caller", [False, True])
async def test_set_state_propagates_home_assistant_rejection(existing, sync_caller):
    app, _plugin, response, state = make_hass_state_context(existing)
    error = ClientResponseError(MagicMock(real_url=response.url), (), status=400, message="Bad Request")
    response.raise_for_status.side_effect = error

    with pytest.raises(ClientResponseError) as exc_info:
        if sync_caller:
            await asyncio.to_thread(ADAPI.set_state, app, "sensor.test", state=0.0, check_existence=False)
        else:
            await ADAPI.set_state(app, "sensor.test", state=0.0, check_existence=False)

    assert exc_info.value is error
    assert state.state["default"] == (
        {"sensor.test": {"state": "old", "attributes": {}}} if existing else {}
    )
    assert state._state_revision == 0
    await asyncio.sleep(0)
    app.AD.events.process_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["disconnected", "timeout", "unexpected_response"])
async def test_set_state_reports_home_assistant_failures(failure):
    app, plugin, response, state = make_hass_state_context(existing=True)
    if failure == "disconnected":
        plugin.connect_event.clear()
    elif failure == "timeout":
        plugin.session.post.side_effect = TimeoutError
    else:
        response.json = AsyncMock(return_value=["unexpected"])

    exception = ValueError if failure == "unexpected_response" else HassConnectionError
    with pytest.raises(exception, match="sensor.test"):
        await ADAPI.set_state(app, "sensor.test", state="new", check_existence=False)

    assert state.state["default"]["sensor.test"]["state"] == "old"
    if failure == "disconnected":
        plugin.session.post.assert_not_called()
    await asyncio.sleep(0)
    app.AD.events.process_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 0.0, False])
@pytest.mark.parametrize("existing", [False, True])
async def test_set_state_sends_falsy_values_to_home_assistant(value, existing):
    app, plugin, response, state = make_hass_state_context(existing)
    response.json = AsyncMock(return_value={"entity_id": "sensor.test", "state": value, "attributes": {}})

    result = await ADAPI.set_state(app, "sensor.test", state=value, check_existence=False)

    payload = plugin.session.post.call_args.kwargs["data"]
    writer = SimpleNamespace(write=AsyncMock())
    await payload.write(writer)
    sent = json.loads(writer.write.await_args.args[0])["state"]
    assert sent == value and type(sent) is type(value)
    assert result["state"] == value and type(result["state"]) is type(value)
    assert state.state["default"]["sensor.test"]["state"] == value


def test_update_namespace_state_recovers_none_and_rejects_none():
    state = object.__new__(State)
    state.logger = MagicMock()
    state.state = {"default": {}}
    state.state["default"] = None

    state.update_namespace_state("default", {"light.test": {"state": "on"}})
    assert state.state["default"] == {"light.test": {"state": "on"}}

    state.update_namespace_state("default", None)
    assert state.state["default"] == {"light.test": {"state": "on"}}


def test_stale_snapshot_does_not_overwrite_newer_event():
    state = object.__new__(State)
    state.AD = MagicMock()
    state.logger = MagicMock()
    state.state = {"default": {"input_boolean.example_flag": {"state": "off"}}}
    state._state_revision = 0
    state._state_revisions = {"default": {}}

    revisions = state.get_namespace_state_revisions("default")
    state.set_state_simple(
        "default",
        "input_boolean.example_flag",
        {"state": "on"},
    )

    state.update_namespace_state(
        "default",
        {"input_boolean.example_flag": {"state": "off"}},
        revisions=revisions,
    )

    assert state.state["default"]["input_boolean.example_flag"]["state"] == "on"


def test_set_state_simple_recreates_deleted_entity():
    state = object.__new__(State)
    state.logger = MagicMock()
    state.state = {"default": {}}
    state._state_revision = 0
    state._state_revisions = {"default": {}}

    state.set_state_simple(
        "default",
        "input_boolean.example_flag",
        {"state": "on"},
    )

    assert state.state["default"]["input_boolean.example_flag"]["state"] == "on"


@pytest.mark.asyncio
async def test_stale_snapshot_does_not_recreate_deleted_entity():
    state = object.__new__(State)
    state.logger = MagicMock()
    state.state = {"default": {"input_boolean.example_flag": {"state": "on"}}}
    state._state_revision = 0
    state._state_revisions = {"default": {}}
    state.AD = MagicMock()

    revisions = state.get_namespace_state_revisions("default")
    await state.remove_entity_simple("default", "input_boolean.example_flag")

    state.update_namespace_state(
        "default",
        {"input_boolean.example_flag": {"state": "on"}},
        revisions=revisions,
    )

    assert "input_boolean.example_flag" not in state.state["default"]
