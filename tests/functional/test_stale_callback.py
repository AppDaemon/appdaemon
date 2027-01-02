import asyncio
import logging

import pytest

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]

APP_NAME = "hello_world"


@pytest.mark.parametrize("asynchronous", [False, True], ids=["thread", "async"])
@pytest.mark.parametrize("app_lifecycle", ["running", "stopped", "removed", "reloaded"])
async def test_app_changes_just_before_callback_runs(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
    app_lifecycle: str,
) -> None:
    """A callback is discarded if its app goes away after the worker has already found the app."""
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        original = apps.objects[APP_NAME]
        calls = []
        finished = asyncio.Event()

        # The worker calls this after it finds the app and before it runs the callback, and again when it's done
        async def update_thread_info(thread_id, callback, *args, **kwargs):
            if callback == "idle":
                finished.set()
                return
            if app_lifecycle != "running":
                await apps.stop_app(APP_NAME, delete=app_lifecycle != "stopped")
            if app_lifecycle == "reloaded":
                await apps.create_app_object(APP_NAME)
                await apps.start_app(APP_NAME)

        monkeypatch.setattr(ad.threading, "update_thread_info", update_thread_info)

        def sync_callback(**kwargs):
            calls.append("called")

        async def async_callback(**kwargs):
            calls.append("called")

        args = {
            "type": "scheduler",
            "function": async_callback if asynchronous else sync_callback,
            "id": "test_stale",
            "objectid": original.id,
            "name": APP_NAME,
            "pin_app": True,
            "pin_thread": 0,
            "kwargs": {},
        }
        caplog.clear()
        if asynchronous:
            await ad.threading.async_worker(args)
        else:
            ad.threading.select_q(args)
        await asyncio.wait_for(finished.wait(), timeout=5)

        discarded = [r for r in caplog.records if r.getMessage() == f"Found stale callback for {APP_NAME} - discarding"]
        assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        if app_lifecycle == "running":
            assert calls == ["called"]
            assert original.callback_counter == 1
            assert not discarded
        else:
            assert calls == []
            assert original.callback_counter == 0
            assert len(discarded) == 1

        if app_lifecycle == "reloaded":
            replacement = apps.objects[APP_NAME]
            assert replacement is not original
            assert replacement.running
            assert replacement.callback_counter == 0
