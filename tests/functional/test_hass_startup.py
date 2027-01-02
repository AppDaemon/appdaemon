"""Starts AppDaemon against a small fake Home Assistant, to check when the apps start."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from appdaemon.exceptions import PersistentNamespaceFailed
from appdaemon.state import State

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


class FakeHomeAssistant:
    """Answers the websocket commands the HASS plugin sends while it starts."""

    def __init__(self, state: str = "RUNNING", failures: tuple[str, ...] = (), fail_on: str = "get_states"):
        self.state = state
        self.fail_on = fail_on
        self.failures = list(failures)
        """What to do with the first ``fail_on`` requests, either "error" or "disconnect" """
        self.entity_exists = False
        """Whether the REST API knows the entity that a startup condition asks for"""
        self.send_states = asyncio.Event()
        self.send_states.set()
        self.states_requested = asyncio.Event()
        self.connections = 0
        self.tasks: set[asyncio.Task] = set()

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        self.ws = ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        await ws.send_json({"type": "auth_required", "ha_version": "test"})
        async for msg in ws:
            # Answer in a task, as Home Assistant answers other requests while it collects the states
            task = asyncio.create_task(self.answer(ws, msg.json()))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        # AppDaemon waits for every task in the loop when it stops, so don't leave any behind
        for task in self.tasks:
            task.cancel()
        return ws

    async def answer(self, ws: web.WebSocketResponse, request: dict) -> None:
        result = None
        match request["type"]:
            case "auth":
                await ws.send_json({"type": "auth_ok", "ha_version": "test"})
                return
            case "get_config":
                result = {"state": self.state}
            case "get_services":
                result = {}
            case "get_states":
                self.states_requested.set()
                await self.send_states.wait()
                result = [{"entity_id": "light.test", "state": "on", "attributes": {}}]
        match self.failures.pop(0) if self.failures and request["type"] == self.fail_on else None:
            case "error":
                error = {"code": "test", "message": "failed"}
                await ws.send_json({"type": "result", "id": request["id"], "success": False, "error": error})
                return
            case "disconnect":
                await ws.close()
                return
        await ws.send_json({"type": "result", "id": request["id"], "success": True, "result": result})

    async def entity(self, request: web.Request) -> web.Response:
        if self.entity_exists:
            return web.json_response({"entity_id": request.match_info["entity"], "state": "on", "attributes": {}})
        return web.json_response({"message": "Entity not found."}, status=404)

    async def fire(self, event_type: str, **data) -> None:
        await self.ws.send_json({"type": "event", "event": {"event_type": event_type, "data": data}})

    async def wait_for_connections(self, count: int) -> None:
        async with asyncio.timeout(5):
            while self.connections < count:
                await asyncio.sleep(0.01)


@pytest.fixture
def start(configured_appdaemon: ConfiguredAppDaemonFunc):
    """Starts AppDaemon with one app, and a HASS plugin for each fake Home Assistant."""

    @asynccontextmanager
    async def _start(*fakes: FakeHomeAssistant, **plugin_cfg):
        plugins, servers = {}, []
        for i, fake in enumerate(fakes):
            app = web.Application()
            app.router.add_get("/api/websocket", fake.websocket)
            app.router.add_get("/api/states/{entity}", fake.entity)
            server = TestServer(app)
            await server.start_server()
            servers.append(server)
            plugins[f"HASS{i}"] = {
                "type": "hass",
                "ha_url": str(server.make_url("/")),
                "token": "test",
                "retry_secs": 0.1,
                "namespace": "default" if i == 0 else f"hass{i}",
                **plugin_cfg,
            }
        try:
            async with (
                asyncio.timeout(20),
                configured_appdaemon(
                    app_cfgs={"read_state": {"module": "read_state_app", "class": "ReadState", "entity": "light.test"}},
                    extra_ad_cfg={"plugins": plugins},
                ) as (ad, caplog),
            ):
                yield ad, caplog
        finally:
            for server in servers:
                await server.close()

    return _start


async def apps_started(ad) -> None:
    await asyncio.wait_for(ad.utility.app_update_event.wait(), 5)


def startup_states(ad) -> list[str | None]:
    """What the app read, once for each time it was initialized."""
    return getattr(ad, "startup_states", [])


async def wait_for_starts(ad, count: int) -> None:
    async with asyncio.timeout(5):
        while len(startup_states(ad)) < count:
            await asyncio.sleep(0.01)


async def assert_apps_waiting(ad) -> None:
    await asyncio.sleep(0.5)
    assert not ad.sched.active, "startup went on too early"


async def test_apps_wait_for_states(start) -> None:
    hass = FakeHomeAssistant()
    hass.send_states.clear()
    async with start(hass) as (ad, _):
        await hass.states_requested.wait()
        await assert_apps_waiting(ad)
        hass.send_states.set()
        await apps_started(ad)
    assert startup_states(ad) == ["on"]


async def test_apps_wait_for_every_plugin(start) -> None:
    fast, slow = FakeHomeAssistant(), FakeHomeAssistant()
    slow.send_states.clear()
    async with start(fast, slow) as (ad, _):
        await slow.states_requested.wait()
        await assert_apps_waiting(ad)
        slow.send_states.set()
        await apps_started(ad)
        assert "light.test" in ad.state.state["hass1"]
    assert startup_states(ad) == ["on"]


@pytest.mark.parametrize("failure", ["error", "disconnect"])
async def test_apps_start_once_after_states_failed(start, failure: str) -> None:
    """The plugin reconnects if it can't get the states, and the apps start after that."""
    hass = FakeHomeAssistant(failures=(failure,))
    async with start(hass) as (ad, caplog):
        await apps_started(ad)
        await asyncio.sleep(0.3)  # time for a second start to show up
        assert ad.plugins.plugin_objs["default"]["object"].is_ready
    assert hass.connections == 2
    assert startup_states(ad) == ["on"]
    assert "because the plugin failed" not in caplog.text
    assert "Processing restart for plugin" not in caplog.text


async def test_apps_restart_after_reconnect(start) -> None:
    """After a disconnect the plugin waits for Home Assistant to run again, then restarts the apps."""
    hass = FakeHomeAssistant()
    async with start(hass) as (ad, _):
        await apps_started(ad)
        plugin = ad.plugins.plugin_objs["default"]["object"]
        hass.state = "STARTING"
        hass.states_requested.clear()
        await hass.ws.close()
        await hass.wait_for_connections(2)
        await asyncio.sleep(0.3)
        assert not plugin.is_ready
        assert not hass.states_requested.is_set()

        await hass.fire("homeassistant_started")
        await wait_for_starts(ad, 2)
        assert plugin.is_ready


async def test_apps_wait_for_startup_conditions(start) -> None:
    """A condition must still be checked if Home Assistant was already running."""
    hass = FakeHomeAssistant()
    async with start(hass, appdaemon_startup_conditions={"event": {"event_type": "go"}}) as (ad, _):
        await assert_apps_waiting(ad)
        await hass.fire("go")
        await apps_started(ad)
    assert startup_states(ad) == ["on"]


@pytest.mark.parametrize("enable_started_event", [True, False])
async def test_apps_wait_for_home_assistant_to_start(start, enable_started_event: bool) -> None:
    hass = FakeHomeAssistant(state="STARTING")
    async with start(hass, enable_started_event=enable_started_event) as (ad, _):
        await assert_apps_waiting(ad)
        assert not hass.states_requested.is_set()
        await hass.fire("homeassistant_started")
        await apps_started(ad)
    assert startup_states(ad) == ["on"]


async def test_stop_while_waiting_for_states(start) -> None:
    hass = FakeHomeAssistant()
    hass.send_states.clear()
    async with start(hass) as (ad, _):
        await hass.states_requested.wait()
    await asyncio.wait_for(ad.utility.loop_task, 5)
    assert startup_states(ad) == []


async def test_apps_start_if_states_cannot_be_stored(start, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(self, namespace, *args, **kwargs):
        raise PersistentNamespaceFailed(namespace, "test")

    monkeypatch.setattr(State, "add_persistent_namespace", fail)
    async with start(FakeHomeAssistant(), persist_entities=True) as (ad, _):
        await apps_started(ad)
        assert not ad.plugins.plugin_objs["default"]["object"].first_time
    assert len(startup_states(ad)) == 1


async def test_reconnect_does_not_start_apps_early(start) -> None:
    """One plugin dropping out and coming back must not start the apps while another is still loading."""
    flaky, slow = FakeHomeAssistant(), FakeHomeAssistant()
    slow.send_states.clear()
    async with start(flaky, slow) as (ad, _):
        await slow.states_requested.wait()
        plugin = ad.plugins.plugin_objs["default"]["object"]
        await asyncio.wait_for(plugin.ready_event.wait(), 5)
        await flaky.ws.close()
        await flaky.wait_for_connections(2)
        await asyncio.wait_for(plugin.ready_event.wait(), 5)
        await assert_apps_waiting(ad)
        assert startup_states(ad) == []

        slow.send_states.set()
        await apps_started(ad)
    assert startup_states(ad) == ["on"]


async def test_apps_start_when_plugin_returns_after_startup(start) -> None:
    """Apps of a plugin that dropped out during startup start once it is back."""
    flaky, other = FakeHomeAssistant(), FakeHomeAssistant()
    other.send_states.clear()
    async with start(flaky, other) as (ad, _):
        await other.states_requested.wait()
        plugin = ad.plugins.plugin_objs["default"]["object"]
        await asyncio.wait_for(plugin.ready_event.wait(), 5)
        flaky.send_states.clear()
        await flaky.ws.close()
        await flaky.wait_for_connections(2)

        other.send_states.set()
        await apps_started(ad)
        assert startup_states(ad) == []

        flaky.send_states.set()
        await wait_for_starts(ad, 1)
        await asyncio.sleep(0.3)
    assert startup_states(ad) == ["on"]


@pytest.mark.parametrize("failure", ["error", "disconnect"])
async def test_apps_start_after_subscribe_failed(start, failure: str) -> None:
    hass = FakeHomeAssistant(failures=(failure,), fail_on="subscribe_events")
    async with start(hass) as (ad, _):
        await apps_started(ad)
    assert hass.connections == 2
    assert startup_states(ad) == ["on"]


@pytest.mark.parametrize("condition", ["event", "state", "existing state", "delay"])
async def test_met_condition_survives_failed_start(start, condition: str) -> None:
    """A condition only has to be met once, even if getting the states fails after that."""
    hass = FakeHomeAssistant(failures=("error",))
    hass.entity_exists = condition == "existing state"
    hass.send_states.clear()
    conditions = {
        "event": {"event": {"event_type": "go"}},
        "state": {"state": {"entity": "sensor.test"}},
        "existing state": {"state": {"entity": "sensor.test"}},
        "delay": {"delay": 1.5},
    }[condition]
    async with start(hass, appdaemon_startup_conditions=conditions) as (ad, _):
        if condition in ("event", "state"):
            await assert_apps_waiting(ad)
            await hass.fire("go")
            await hass.fire("state_changed", entity_id="sensor.test", new_state={"state": "on"}, old_state=None)
        await hass.states_requested.wait()
        hass.entity_exists = False
        hass.send_states.set()
        await hass.wait_for_connections(2)
        await asyncio.wait_for(ad.utility.app_update_event.wait(), 1)
    assert startup_states(ad) == ["on"]


async def test_met_condition_survives_disconnect(start) -> None:
    """Only the condition that wasn't met yet is waited for after a disconnect."""
    hass = FakeHomeAssistant()
    conditions = {"event": {"event_type": "go"}, "state": {"entity": "sensor.test"}}
    async with start(hass, appdaemon_startup_conditions=conditions) as (ad, _):
        await assert_apps_waiting(ad)
        await hass.fire("go")
        await asyncio.sleep(0.1)
        await hass.ws.close()
        await hass.wait_for_connections(2)
        await assert_apps_waiting(ad)
        await hass.fire("state_changed", entity_id="sensor.test", new_state={"state": "on"}, old_state=None)
        await apps_started(ad)
    assert startup_states(ad) == ["on"]


async def test_unmet_condition_is_checked_after_disconnect(start) -> None:
    """The entity can show up while AppDaemon is disconnected, and then there is no event for it."""
    hass = FakeHomeAssistant()
    async with start(hass, appdaemon_startup_conditions={"state": {"entity": "sensor.test"}}) as (ad, _):
        await assert_apps_waiting(ad)
        hass.entity_exists = True
        await hass.ws.close()
        await apps_started(ad)
    assert startup_states(ad) == ["on"]


async def test_reconnect_checks_conditions_again(start) -> None:
    hass = FakeHomeAssistant()
    conditions = {"event": {"event_type": "go"}}
    async with start(hass, appdaemon_startup_conditions=conditions, plugin_startup_conditions=conditions) as (ad, _):
        await assert_apps_waiting(ad)
        await hass.fire("go")
        await apps_started(ad)

        await hass.ws.close()
        await hass.wait_for_connections(2)
        await asyncio.sleep(0.5)
        assert len(startup_states(ad)) == 1
        await hass.fire("go")
        await wait_for_starts(ad, 2)


async def test_stop_during_reconnect_closes_connection(start) -> None:
    hass = FakeHomeAssistant()
    async with start(hass) as (ad, _):
        await apps_started(ad)
        plugin = ad.plugins.plugin_objs["default"]["object"]
        hass.send_states.clear()
        hass.states_requested.clear()
        await hass.ws.close()
        await hass.states_requested.wait()
        assert not ad.plugins.plugin_objs["default"]["active"]
        await ad.stop()
        assert plugin.ws.closed
        assert plugin.session.closed
