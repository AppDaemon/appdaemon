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

STARTED = "State at startup: on"
EMPTY = "State at startup: None"


class FakeHomeAssistant:
    """Answers the websocket commands the HASS plugin sends while it starts."""

    def __init__(self, state: str = "RUNNING", failures: tuple[str, ...] = ()):
        self.state = state
        self.failures = list(failures)
        """What to do with the first get_states requests, either "error" or "disconnect" """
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
                match self.failures.pop(0) if self.failures else None:
                    case "error":
                        error = {"code": "test", "message": "no states"}
                        await ws.send_json({"type": "result", "id": request["id"], "success": False, "error": error})
                        return
                    case "disconnect":
                        await ws.close()
                        return
                result = [{"entity_id": "light.test", "state": "on", "attributes": {}}]
        await ws.send_json({"type": "result", "id": request["id"], "success": True, "result": result})

    async def fire(self, event_type: str) -> None:
        await self.ws.send_json({"type": "event", "event": {"event_type": event_type, "data": {}}})


@pytest.fixture
def start(configured_appdaemon: ConfiguredAppDaemonFunc):
    """Starts AppDaemon with one app, and a HASS plugin for each fake Home Assistant."""

    @asynccontextmanager
    async def _start(*fakes: FakeHomeAssistant, **plugin_cfg):
        plugins, servers = {}, []
        for i, fake in enumerate(fakes):
            app = web.Application()
            app.router.add_get("/api/websocket", fake.websocket)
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


async def assert_apps_waiting(ad) -> None:
    await asyncio.sleep(0.5)
    assert not ad.sched.active, "startup went on too early"


async def test_apps_wait_for_states(start) -> None:
    hass = FakeHomeAssistant()
    hass.send_states.clear()
    async with start(hass) as (ad, caplog):
        await hass.states_requested.wait()
        await assert_apps_waiting(ad)
        hass.send_states.set()
        await apps_started(ad)
    assert STARTED in caplog.text
    assert EMPTY not in caplog.text


async def test_apps_wait_for_every_plugin(start) -> None:
    fast, slow = FakeHomeAssistant(), FakeHomeAssistant()
    slow.send_states.clear()
    async with start(fast, slow) as (ad, caplog):
        await slow.states_requested.wait()
        await assert_apps_waiting(ad)
        slow.send_states.set()
        await apps_started(ad)
        assert "light.test" in ad.state.state["hass1"]
    assert STARTED in caplog.text


@pytest.mark.parametrize("failure", ["error", "disconnect"])
async def test_apps_start_once_after_states_failed(start, failure: str) -> None:
    """The plugin reconnects if it can't get the states, and the apps start after that."""
    hass = FakeHomeAssistant(failures=(failure,))
    async with start(hass) as (ad, caplog):
        await apps_started(ad)
        await asyncio.sleep(0.3)  # time for a second start to show up
        assert ad.plugins.plugin_objs["default"]["object"].is_ready
    assert hass.connections == 2
    assert caplog.text.count(STARTED) == 1
    assert EMPTY not in caplog.text
    assert "because the plugin failed" not in caplog.text
    assert "Processing restart for plugin" not in caplog.text


async def test_apps_restart_after_reconnect(start) -> None:
    """After a disconnect the plugin waits for Home Assistant to run again, then restarts the apps."""
    hass = FakeHomeAssistant()
    async with start(hass) as (ad, caplog):
        await apps_started(ad)
        plugin = ad.plugins.plugin_objs["default"]["object"]
        hass.state = "STARTING"
        hass.states_requested.clear()
        await hass.ws.close()
        async with asyncio.timeout(5):
            while hass.connections < 2:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        assert not plugin.is_ready
        assert not hass.states_requested.is_set()

        await hass.fire("homeassistant_started")
        async with asyncio.timeout(5):
            while caplog.text.count(STARTED) < 2:
                await asyncio.sleep(0.01)
        assert plugin.is_ready


async def test_apps_wait_for_startup_conditions(start) -> None:
    """A condition must still be checked if Home Assistant was already running."""
    hass = FakeHomeAssistant()
    async with start(hass, appdaemon_startup_conditions={"event": {"event_type": "go"}}) as (ad, caplog):
        await assert_apps_waiting(ad)
        await hass.fire("go")
        await apps_started(ad)
    assert STARTED in caplog.text


@pytest.mark.parametrize("enable_started_event", [True, False])
async def test_apps_wait_for_home_assistant_to_start(start, enable_started_event: bool) -> None:
    hass = FakeHomeAssistant(state="STARTING")
    async with start(hass, enable_started_event=enable_started_event) as (ad, caplog):
        await assert_apps_waiting(ad)
        assert not hass.states_requested.is_set()
        await hass.fire("homeassistant_started")
        await apps_started(ad)
    assert STARTED in caplog.text


async def test_stop_while_waiting_for_states(start) -> None:
    hass = FakeHomeAssistant()
    hass.send_states.clear()
    async with start(hass) as (ad, caplog):
        await hass.states_requested.wait()
    await asyncio.wait_for(ad.utility.loop_task, 5)
    assert "State at startup" not in caplog.text


async def test_apps_start_if_states_cannot_be_stored(start, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(self, namespace, *args, **kwargs):
        raise PersistentNamespaceFailed(namespace, "test")

    monkeypatch.setattr(State, "add_persistent_namespace", fail)
    async with start(FakeHomeAssistant(), persist_entities=True) as (ad, caplog):
        await apps_started(ad)
    assert "State at startup" in caplog.text


async def test_reconnect_does_not_start_apps_early(start) -> None:
    """One plugin dropping out and coming back must not start the apps while another is still loading."""
    flaky, slow = FakeHomeAssistant(), FakeHomeAssistant()
    slow.send_states.clear()
    async with start(flaky, slow) as (ad, caplog):
        await slow.states_requested.wait()
        plugin = ad.plugins.plugin_objs["default"]["object"]
        await asyncio.wait_for(plugin.ready_event.wait(), 5)
        await flaky.ws.close()
        async with asyncio.timeout(5):
            while flaky.connections < 2:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(plugin.ready_event.wait(), 5)
        await assert_apps_waiting(ad)
        assert "State at startup" not in caplog.text

        slow.send_states.set()
        await apps_started(ad)
    assert caplog.text.count(STARTED) == 1


async def test_apps_start_when_plugin_returns_after_startup(start) -> None:
    """Apps of a plugin that dropped out during startup start once it is back."""
    flaky, other = FakeHomeAssistant(), FakeHomeAssistant()
    other.send_states.clear()
    async with start(flaky, other) as (ad, caplog):
        await other.states_requested.wait()
        plugin = ad.plugins.plugin_objs["default"]["object"]
        await asyncio.wait_for(plugin.ready_event.wait(), 5)
        flaky.send_states.clear()
        await flaky.ws.close()
        async with asyncio.timeout(5):
            while flaky.connections < 2:
                await asyncio.sleep(0.01)

        other.send_states.set()
        await apps_started(ad)
        assert "State at startup" not in caplog.text

        flaky.send_states.set()
        async with asyncio.timeout(5):
            while STARTED not in caplog.text:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
    assert caplog.text.count(STARTED) == 1
