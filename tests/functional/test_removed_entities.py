import asyncio

import pytest

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


@pytest.mark.parametrize("asynchronous", [False, True], ids=["thread", "async"])
async def test_finished_timer_leaves_no_entity(configured_appdaemon: ConfiguredAppDaemonFunc, asynchronous: bool) -> None:
    async with configured_appdaemon(app_cfgs={"app": {"module": "hello", "class": "HelloWorld"}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        finished = asyncio.Event()

        async def async_callback(**kwargs):
            finished.set()

        def sync_callback(**kwargs):
            ad.loop.call_soon_threadsafe(finished.set)

        app = ad.app_management.objects["app"].object
        handle = await app.run_in(async_callback if asynchronous else sync_callback, 0.1)
        assert ad.state.entity_exists("admin", f"scheduler_callback.{handle}")

        await asyncio.wait_for(finished.wait(), timeout=5)
        await asyncio.sleep(0.2)  # Leave time for the queued events
        assert not ad.state.entity_exists("admin", f"scheduler_callback.{handle}")


async def test_queued_events_do_not_change_the_state(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    """The events for these changes are only processed after all of them have been made."""
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        for state in ("old", "new"):
            await ad.state.set_state("test", "default", "sensor.kept", state=state)
        await ad.state.set_state("test", "default", "sensor.removed", state="on")
        await ad.state.remove_entity("default", "sensor.removed")

        for _ in range(20):
            await asyncio.sleep(0)
            assert await ad.state.get_state("test", "default", "sensor.kept") == "new"
            assert not ad.state.entity_exists("default", "sensor.removed")


async def test_state_from_an_event_is_saved(configured_appdaemon: ConfiguredAppDaemonFunc) -> None:
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        data = {"entity_id": "sensor.test", "old_state": None, "new_state": {"state": "on", "attributes": {}}}
        await ad.events.process_event("default", {"event_type": "state_changed", "data": data})
        assert await ad.state.get_state("test", "default", "sensor.test") == "on"
