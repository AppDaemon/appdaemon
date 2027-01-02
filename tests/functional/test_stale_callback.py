import asyncio
import logging

import pytest
from appdaemon.adapi import ADAPI
from appdaemon.appdaemon import AppDaemon

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]

APP_NAME = "hello_world"
STALE_WARNING = f"Found stale callback for {APP_NAME} - discarding"


async def change_app(ad: AppDaemon, app_lifecycle: str) -> None:
    """Stops, removes or reloads the app"""
    if app_lifecycle != "running":
        await ad.app_management.stop_app(APP_NAME, delete=app_lifecycle != "stopped")
    if app_lifecycle == "reloaded":
        await ad.app_management.create_app_object(APP_NAME)
        await ad.app_management.start_app(APP_NAME)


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
            await change_app(ad, app_lifecycle)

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

        discarded = [r for r in caplog.records if r.getMessage() == STALE_WARNING]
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


@pytest.mark.parametrize("constraint_level", ["app", "callback"])
@pytest.mark.parametrize("app_lifecycle", ["running", "stopped", "removed", "reloaded"])
async def test_app_changes_while_constraints_are_checked(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    constraint_level: str,
    app_lifecycle: str,
) -> None:
    """A callback is discarded if its app goes away during one of its constraints, without checking the rest of them."""
    constraints = {"first": 1, "second": 2}
    app_cfg = {"module": "hello", "class": "HelloWorld"}
    if constraint_level == "app":
        app_cfg.update(constraints)

    async with configured_appdaemon(app_cfgs={APP_NAME: app_cfg}) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        original = ad.app_management.objects[APP_NAME]
        checked = []
        queued = []

        async def first(self, value):
            checked.append("first")
            await change_app(ad, app_lifecycle)
            return True

        async def second(self, value):
            checked.append("second")
            return True

        # Set on the class so that they also apply to a reloaded app
        app_class = type(original.object)
        monkeypatch.setattr(app_class, "first", first, raising=False)
        monkeypatch.setattr(app_class, "second", second, raising=False)
        monkeypatch.setattr(app_class, "constraints", property(lambda self: list(constraints), lambda self, value: None), raising=False)
        monkeypatch.setattr(ad.threading, "select_q", queued.append)

        args = {
            "type": "scheduler",
            "function": lambda **kwargs: None,
            "id": "test_stale",
            "objectid": original.id,
            "name": APP_NAME,
            "pin_app": True,
            "pin_thread": 0,
            "kwargs": constraints if constraint_level == "callback" else {},
        }
        caplog.clear()
        executed = await ad.threading.dispatch_worker(APP_NAME, args)

        discarded = [r for r in caplog.records if r.getMessage() == STALE_WARNING]
        if app_lifecycle == "running":
            assert executed is True
            assert checked == ["first", "second"]
            assert len(queued) == 1
            assert not discarded
        else:
            assert executed is False
            assert checked == ["first"]
            assert not queued
            assert len(discarded) == 1


@pytest.mark.parametrize("attribute", [None, "all"])
async def test_state_change_while_another_app_stops(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    attribute: str | None,
) -> None:
    """An app still gets a state change that happens while another app with the same listener is being removed."""
    app_cfg = {"module": "hello", "class": "HelloWorld"}
    async with configured_appdaemon(app_cfgs={"stopping": app_cfg, "other": app_cfg}) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        called = {name: asyncio.Event() for name in ("stopping", "other")}

        def make_callback(name: str):
            async def callback(*args, **kwargs):
                called[name].set()

            return callback

        # The stopping app is first, so its callback is checked first
        for name in called:
            await apps.objects[name].object.listen_state(make_callback(name), "sensor.test", attribute=attribute, namespace="default")

        # This runs after the app is removed and before its callbacks are
        increase_inactive_apps = apps.increase_inactive_apps

        async def change_state(name: str) -> None:
            assert name not in apps.objects
            assert name in ad.callbacks.callbacks
            data = {"entity_id": "sensor.test", "old_state": {"state": "off"}, "new_state": {"state": "on"}}
            await ad.state.process_state_callbacks("default", {"event_type": "state_changed", "data": data})
            await increase_inactive_apps(name)

        monkeypatch.setattr(apps, "increase_inactive_apps", change_state)
        await apps.stop_app("stopping", delete=True)

        await asyncio.wait_for(called["other"].wait(), timeout=5)
        assert not called["stopping"].is_set()


@pytest.fixture
def constrained_app(monkeypatch: pytest.MonkeyPatch):
    """Returns a function that makes ``first`` change the app and ``second`` always pass"""

    def constrain(ad: AppDaemon, app_lifecycle: str) -> ADAPI:
        async def first(self, value):
            await change_app(ad, app_lifecycle)
            return True

        async def second(self, value):
            return True

        app = ad.app_management.objects[APP_NAME].object
        # Set on the class so that they also apply to a reloaded app
        monkeypatch.setattr(type(app), "first", first, raising=False)
        monkeypatch.setattr(type(app), "second", second, raising=False)
        monkeypatch.setattr(type(app), "constraints", property(lambda self: ["first", "second"], lambda self, value: None), raising=False)
        return app

    return constrain


def timer_exists(ad: AppDaemon, handle: str) -> bool:
    return ad.sched.timer_running(APP_NAME, handle) or ad.state.entity_exists("admin", f"scheduler_callback.{handle}")


def get_errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("timer", ["run_in", "run_every", "duration"])
@pytest.mark.parametrize("app_lifecycle", ["stopped", "removed", "reloaded"])
async def test_app_changes_while_timer_constraints_are_checked(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    constrained_app,
    timer: str,
    app_lifecycle: str,
) -> None:
    """A timer is dropped if its app goes away during a constraint, without delaying another app's timer."""
    app_cfg = {"module": "hello", "class": "HelloWorld"}
    async with configured_appdaemon(app_cfgs={APP_NAME: app_cfg, "other": app_cfg}) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        app = constrained_app(ad, app_lifecycle)
        calls = []
        other_called = asyncio.Event()

        async def callback(*args, **kwargs):
            calls.append("called")

        async def other_callback(**kwargs):
            other_called.set()

        constraints = {"first": 1, "second": 2}
        caplog.clear()
        match timer:
            case "run_in":
                handle = await app.run_in(callback, 0.2, **constraints)
            case "run_every":
                handle = await app.run_every(callback, "now+0.2", 60, **constraints)
            case "duration":
                listener = await app.listen_state(callback, "sensor.test", duration=0.2, namespace="default", **constraints)
                data = {"entity_id": "sensor.test", "old_state": {"state": "off"}, "new_state": {"state": "on"}}
                await ad.state.process_state_callbacks("default", {"event_type": "state_changed", "data": data})
                handle = ad.callbacks.callbacks[APP_NAME][listener]["kwargs"]["__duration"]

        # Due at the same time, so that it runs in the same pass of the scheduler
        due = ad.sched.schedule[APP_NAME][handle]["timestamp"]
        await ad.sched.insert_schedule("other", due, other_callback, False, None)

        await asyncio.wait_for(other_called.wait(), timeout=5)
        assert (await ad.sched.get_now() - due).total_seconds() < 0.7
        assert not get_errors(caplog)
        assert calls == []
        assert not timer_exists(ad, handle)


@pytest.mark.parametrize("timer", ["run_in", "run_every"])
async def test_timer_due_while_app_is_removed(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    timer: str,
) -> None:
    """A timer is dropped if it comes due after its app is removed and before its schedule is."""
    app_cfg = {"module": "hello", "class": "HelloWorld"}
    async with configured_appdaemon(app_cfgs={APP_NAME: app_cfg}) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        app = ad.app_management.objects[APP_NAME].object
        calls = []

        async def callback(**kwargs):
            calls.append("called")

        caplog.clear()
        if timer == "run_in":
            handle = await app.run_in(callback, 0.2)
        else:
            handle = await app.run_every(callback, "now+0.2", 60)

        # Removing the app has to wait for this lock before it can clear the schedule
        async with ad.callbacks.callbacks_lock:
            stopping = asyncio.create_task(ad.app_management.stop_app(APP_NAME, delete=True))
            async with asyncio.timeout(5):
                while timer_exists(ad, handle):
                    await asyncio.sleep(0.05)
            assert APP_NAME not in ad.app_management.objects
            assert not stopping.done()
        await stopping

        assert not get_errors(caplog)
        assert calls == []
        assert not timer_exists(ad, handle)


async def test_timer_error_while_app_is_removed(configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error in a timer whose app has just been removed doesn't delay another app's timer."""
    app_cfg = {"module": "hello", "class": "HelloWorld"}
    async with configured_appdaemon(app_cfgs={APP_NAME: app_cfg, "other": app_cfg}) as (ad, _):
        await ad.utility.app_update_event.wait()
        app = ad.app_management.objects[APP_NAME].object
        other_called = asyncio.Event()
        dispatch_worker = ad.threading.dispatch_worker

        async def callback(**kwargs):
            pass

        async def other_callback(**kwargs):
            other_called.set()

        async def fail_after_removal(name: str, args: dict):
            if name == APP_NAME:
                await ad.app_management.terminate_app(APP_NAME, delete=True)
                raise RuntimeError("broken timer")
            return await dispatch_worker(name, args)

        monkeypatch.setattr(ad.threading, "dispatch_worker", fail_after_removal)
        handle = await app.run_in(callback, 0.2)
        due = ad.sched.schedule[APP_NAME][handle]["timestamp"]
        await ad.sched.insert_schedule("other", due, other_callback, False, None)

        await asyncio.wait_for(other_called.wait(), timeout=5)
        assert (await ad.sched.get_now() - due).total_seconds() < 0.7
        assert not timer_exists(ad, handle)
