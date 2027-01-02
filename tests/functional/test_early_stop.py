import asyncio
from time import perf_counter

import pytest
from appdaemon.plugin_management import PluginManagement

from tests.conftest import ConfiguredAppDaemonFunc


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("timewarp", [1, 2], ids=["real_time", "time_travel"])
async def test_stop_while_waiting_for_plugins(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    timewarp: int,
) -> None:
    """Everything is stopped, and quickly, even if the scheduler never started."""
    monkeypatch.setattr(PluginManagement, "_ready_events", lambda self: [("never_ready", asyncio.Event())])
    stopped = []

    async with configured_appdaemon(extra_ad_cfg={"timewarp": timewarp}) as (ad, caplog):
        async with asyncio.timeout(5):
            while "Waiting for plugins to be ready" not in caplog.text:
                await asyncio.sleep(0.01)
        monkeypatch.setattr(ad.state, "stop", lambda stop=ad.state.stop: (stop(), stopped.append("state")))
        monkeypatch.setattr(ad.threading, "stop", lambda stop=ad.threading.stop: (stop(), stopped.append("threading")))

        event = asyncio.create_task(ad.events.process_event("default", {"event_type": "test", "data": {}}))
        await asyncio.sleep(0.1)
        assert event.done() is (timewarp == 1), "With time travel, the event waits for the scheduler"
        start = perf_counter()

    assert perf_counter() - start < 1
    assert stopped == ["state", "threading"]
    assert event.done()
