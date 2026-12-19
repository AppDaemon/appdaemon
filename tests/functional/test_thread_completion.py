import asyncio
import logging
from datetime import timedelta

import pytest
from appdaemon.utils.str import dt_to_str

from tests.conftest import ConfiguredAppDaemonFunc


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("thread_id", ["thread-0", "async"])
@pytest.mark.parametrize("duration", [1, 12], ids=["fast", "slow"])
@pytest.mark.parametrize("app_lifecycle, expected_app_state", [
    ("retained", "idle"),
    ("removed", "terminated"),
    ("replaced", "created"),
])
async def test_completed_callback_returns_to_idle(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    thread_id: str,
    duration: int,
    app_lifecycle: str,
    expected_app_state: str,
) -> None:
    """Completion clears thread state even for a slow or unloaded callback."""
    app_name = "hello_world"
    callback = "HelloWorld.callback for hello_world"
    handle = "test_completion"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs, loggers=["_threading"]) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        app_id = ad.app_management.objects[app_name].id
        # Avoid duplicate DEBUG messages replacing the warning in DuplicateFilter.
        with caplog.at_level(logging.WARNING, logger=ad.threading.logger.name):
            await ad.state.add_entity("admin", f"scheduler_callback.{handle}", "active")
            await ad.threading.update_thread_info(thread_id, callback, app_name, "scheduler", handle, False, app_id=app_id)
            assert await ad.threading.get_state("sensor.threads_current_busy") == 1
            now = await ad.sched.get_now()
            await ad.state.set_state(
                "test",
                "admin",
                f"thread.{thread_id}",
                time_called=dt_to_str(now - timedelta(seconds=duration), ad.tz),
            )
            if app_lifecycle != "retained":
                await ad.app_management.stop_app(app_name, delete=True)
            if app_lifecycle == "replaced":
                assert await ad.app_management.create_app_object(app_name) is not None
            await asyncio.sleep(0)
            caplog.clear()

            await ad.threading.update_thread_info(thread_id, "idle", app_name, "scheduler", handle, False, app_id=app_id)

            assert await ad.state.get_state("test", "admin", f"thread.{thread_id}") == "idle"
            assert await ad.threading.get_state("sensor.threads_current_busy") == 0
            assert await ad.threading.get_state("sensor.callbacks_total_executed") == 1
            app_state = await ad.state.get_state("test", "admin", f"app.{app_name}", attribute="all")
            assert app_state["state"] == expected_app_state
            expected_callbacks = 1 if app_lifecycle == "retained" else 0
            assert app_state["attributes"]["totalcallbacks"] == expected_callbacks
            assert app_state["attributes"]["instancecallbacks"] == expected_callbacks
            warnings = [
                record.getMessage()
                for record in caplog.records
                if record.levelno == logging.WARNING and "Excessive time spent in callback" in record.getMessage()
            ]
            if duration == 12:
                assert len(warnings) == 1
                assert callback in warnings[0]
            else:
                assert not warnings
