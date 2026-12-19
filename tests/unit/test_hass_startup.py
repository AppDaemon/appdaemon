"""Tests for the HassPlugin startup sequence."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.models.config.plugin import HASSConfig
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.state import State
from pydantic import ValidationError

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
        (True, ["started"]),
    ],
)
async def test_services_refreshed_after_home_assistant_started(is_ready: bool, expected: list[str]):
    """Services are fetched again only if the plugin had to wait for Home Assistant to start."""
    calls = []
    plugin = MagicMock()
    plugin.first_time = True
    plugin.is_ready = is_ready
    plugin.config.enable_started_event = True
    plugin.websocket_send_json = AsyncMock(return_value={"success": True, "ad_duration": 0})
    plugin.wait_for_conditions = AsyncMock()
    plugin.ready_event.wait = AsyncMock(side_effect=lambda: calls.append("ready"))
    plugin.get_hass_services = AsyncMock(side_effect=lambda: calls.append("services"))
    plugin.get_hass_config = AsyncMock(return_value={})
    plugin.get_complete_state = AsyncMock(return_value={})
    plugin.notify_plugin_started = AsyncMock(side_effect=lambda **_: calls.append("started"))

    await HassPlugin.__post_auth__(plugin)

    assert calls == expected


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
    state.AD.tz = timezone.utc
    state.AD.sched.get_now = AsyncMock(return_value=datetime.now(timezone.utc))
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
