import asyncio
import logging
import threading
from datetime import timedelta
from queue import Queue
from unittest.mock import AsyncMock

import appdaemon.threads as threads_module
import pytest
from appdaemon.runtime_activity import CALLBACK_COMPLETIONS, CALLBACK_DISPATCHES
from appdaemon.utils.str import dt_to_str

from tests.conftest import ConfiguredAppDaemonFunc


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_thread_timestamps_and_app_callback_counts_survive_reinitialization(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_name = "hello_world"
    async with configured_appdaemon(app_cfgs={app_name: {"module": "hello", "class": "HelloWorld"}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.state.add_entity("admin", "scheduler_callback.metrics_test", "active")
        first = "2024-01-01T00:00:00+00:00"
        second = "2024-01-01T00:00:01+00:00"
        timestamps = iter([first, second])
        monkeypatch.setattr(threads_module, "dt_to_str", lambda *args, **kwargs: next(timestamps))
        app_id = ad.app_management.objects[app_name].id
        await ad.threading.update_thread_info("async", "callback", app_name, "scheduler", "metrics_test", False, app_id=app_id)
        assert await ad.threading.get_state("sensor.threads_max_busy") == 1
        assert await ad.threading.get_state("sensor.threads_max_busy_time") == first
        await ad.threading.update_thread_info("async", "idle", app_name, "scheduler", "metrics_test", False, app_id=app_id)
        assert await ad.threading.get_state("sensor.threads_last_action_time") == second
        assert await ad.threading.get_state("sensor.threads_max_busy_time") == first
        entity = await ad.state.get_state("test", "admin", f"app.{app_name}", attribute="all")
        assert entity["attributes"]["totalcallbacks"] == 1
        assert entity["attributes"]["instancecallbacks"] == 1
        await ad.app_management.stop_app(app_name, delete=True)
        assert await ad.app_management.create_app_object(app_name) is not None
        entity = await ad.state.get_state("test", "admin", f"app.{app_name}", attribute="all")
        assert entity["attributes"]["totalcallbacks"] == 1
        assert entity["attributes"]["instancecallbacks"] == 0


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


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_overlapping_callbacks_keep_busy_count_balanced(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        app_id = ad.app_management.objects[app_name].id
        await ad.state.add_entity("admin", "scheduler_callback.busy_test", "active")

        async def start():
            await ad.threading.update_thread_info(
                "async", "callback", app_name, "scheduler", "busy_test", False, app_id=app_id,
            )

        async def finish_after_yield():
            await asyncio.sleep(0)
            await ad.threading.update_thread_info(
                "async", "idle", app_name, "scheduler", "busy_test", False, app_id=app_id,
            )

        await asyncio.gather(start(), finish_after_yield(), start())
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 1
        await ad.threading.update_thread_info(
            "async", "idle", app_name, "scheduler", "busy_test", False, app_id=app_id,
        )
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_callback_setup_failure_does_not_decrement_busy_count(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()

        async def callback(event, data, **kwargs):
            pytest.fail("A callback with invalid setup must not execute")

        def fail_setup(app, kwargs):
            raise ValueError("callback setup failed")

        monkeypatch.setattr(ad.events, "sanitize_event_kwargs", fail_setup)
        args = {
            "type": "event", "function": callback, "id": "setup_test",
            "objectid": ad.app_management.objects[app_name].id, "name": app_name,
            "kwargs": {}, "event": "test", "data": {},
        }
        for _ in range(3):
            with pytest.raises(ValueError, match="callback setup failed"):
                await ad.threading.async_worker(args)
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 0


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_sync_callback_setup_failure_completes_queue_without_decrementing(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()

        def callback(event, data, **kwargs):
            pytest.fail("A callback with invalid setup must not execute")

        def fail_setup(app, kwargs):
            raise ValueError("callback setup failed")

        queue = Queue()
        queue.put({
            "type": "event", "function": callback, "id": "setup_test",
            "objectid": ad.app_management.objects[app_name].id, "name": app_name,
            "kwargs": {}, "event": "test", "data": {},
        })
        monkeypatch.setattr(ad.threading, "get_q", lambda thread_id: queue)
        monkeypatch.setattr(ad.events, "sanitize_event_kwargs", fail_setup)
        with pytest.raises(ValueError, match="callback setup failed"):
            await asyncio.to_thread(ad.threading.worker)
        assert queue.unfinished_tasks == 0
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 0


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelled_callback_returns_busy_count_to_zero(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        started = asyncio.Event()

        async def callback(event, data, **kwargs):
            started.set()
            await asyncio.Event().wait()

        await ad.state.add_entity("admin", "event_callback.cancel_test", "active")
        args = {
            "type": "event", "function": callback, "id": "cancel_test",
            "objectid": ad.app_management.objects[app_name].id, "name": app_name,
            "kwargs": {}, "event": "test", "data": {},
        }
        task = asyncio.create_task(ad.threading.async_worker(args))
        await asyncio.wait_for(started.wait(), timeout=1)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 1


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_concurrent_async_callbacks_balance_busy_count(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        all_started = asyncio.Event()
        release = asyncio.Event()
        started = 0

        async def callback(event, data, **kwargs):
            nonlocal started
            started += 1
            if started == 8:
                all_started.set()
            await release.wait()

        await ad.state.add_entity("admin", "event_callback.concurrent_test", "active")
        args = {
            "type": "event", "function": callback, "id": "concurrent_test",
            "objectid": ad.app_management.objects[app_name].id, "name": app_name,
            "kwargs": {}, "event": "test", "data": {},
        }
        tasks = [asyncio.create_task(ad.threading.async_worker({**args, "kwargs": {}})) for _ in range(8)]
        await asyncio.wait_for(all_started.wait(), timeout=1)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 8
        release.set()
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.threads_max_busy") == 8
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 8


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("failure", ["error", "cancellation"])
async def test_callback_start_bookkeeping_failure_rolls_back_busy_count(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        original_set_state = ad.threading.set_state
        entered = asyncio.Event()

        async def fail_thread_update(entity, **kwargs):
            if entity == "thread.async":
                if failure == "error":
                    raise ValueError("thread update failed")
                entered.set()
                await asyncio.Event().wait()
            return await original_set_state(entity, **kwargs)

        async def callback(event, data, **kwargs):
            pytest.fail("A callback with failed start bookkeeping must not execute")

        monkeypatch.setattr(ad.threading, "set_state", fail_thread_update)
        args = {
            "type": "event", "function": callback, "id": "start_failure",
            "objectid": ad.app_management.objects[app_name].id, "name": app_name,
            "kwargs": {}, "event": "test", "data": {},
        }
        if failure == "error":
            with pytest.raises(ValueError, match="thread update failed"):
                await ad.threading.async_worker(args)
        else:
            task = asyncio.create_task(ad.threading.async_worker(args))
            await asyncio.wait_for(entered.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 0


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("start_recorded", [False, True])
async def test_sync_callback_with_timed_out_start_still_counts_completion(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch, start_recorded: bool,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        calls = []
        executed = []
        original_run = threads_module.run_coroutine_threadsafe

        def callback(event, data, **kwargs):
            executed.append(True)

        def timed_out_start(owner, coro):
            calls.append(coro)
            if len(calls) == 1:
                if start_recorded:
                    original_run(owner, coro)
                else:
                    coro.close()
                return None
            return original_run(owner, coro)

        def run_worker():
            thread = threading.current_thread()
            original_name = thread.name
            thread.name = "thread-0"
            try:
                ad.threading.worker()
            finally:
                thread.name = original_name

        queue = Queue()
        queue.put({
            "type": "event", "function": callback, "id": "timeout_test",
            "objectid": ad.app_management.objects[app_name].id, "name": app_name,
            "kwargs": {}, "event": "test", "data": {},
        })
        queue.put(None)
        monkeypatch.setattr(ad.threading, "get_q", lambda thread_id: queue)
        monkeypatch.setattr(threads_module, "run_coroutine_threadsafe", timed_out_start)
        await asyncio.to_thread(run_worker)
        assert executed == [True]
        assert len(calls) == 2
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 1
        assert ad.activity.snapshot()[0][CALLBACK_COMPLETIONS] == 1


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_completion_and_cancelled_start_share_busy_accounting(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.state.add_entity("admin", "event_callback.race_test", "active")
        original_set_state = ad.threading.set_state
        entered = asyncio.Event()
        token = [False]

        async def block_start(entity, **kwargs):
            if entity == "thread.async" and kwargs.get("state") == "callback":
                entered.set()
                await asyncio.Event().wait()
            return await original_set_state(entity, **kwargs)

        monkeypatch.setattr(ad.threading, "set_state", block_start)
        task = asyncio.create_task(ad.threading.update_thread_info(
            "async", "callback", app_name, "event", "race_test", False, _busy_token=token,
        ))
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 1
        await ad.threading.update_thread_info(
            "async", "idle", app_name, "event", "race_test", False, _busy_token=token,
        )
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.callbacks_total_executed") == 1


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_sync_callback_increments_and_decrements_busy_count(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()

        def callback(event, data, **kwargs):
            pass

        await ad.events.add_event_callback(app_name, "default", callback, "busy_sync_test")
        await ad.events.process_event("default", {"event_type": "busy_sync_test", "data": {}})
        async with asyncio.timeout(5):
            while await ad.threading.get_state("sensor.callbacks_total_executed") != 1:
                await asyncio.sleep(0.01)
        assert await ad.threading.get_state("sensor.threads_current_busy") == 0
        assert await ad.threading.get_state("sensor.threads_max_busy") == 1
        totals = ad.activity.snapshot()[0]
        assert totals[CALLBACK_DISPATCHES] == totals[CALLBACK_COMPLETIONS] == 1


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_local_state_notifications_do_not_restore_removed_entities(
    configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_name = "hello_world"
    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.state.add_entity("default", "sensor.replay_test", "initial")
        await asyncio.sleep(0)
        callbacks = AsyncMock(wraps=ad.state.process_state_callbacks)
        monkeypatch.setattr(ad.state, "process_state_callbacks", callbacks)
        subscription, _ = ad.state._state_feed.subscribe(ad.state.state, lambda reason: None)
        try:
            await ad.state.set_state("test", "default", "sensor.replay_test", state="first")
            await ad.state.set_state("test", "default", "sensor.replay_test", state="second")
            await ad.state.remove_entity_simple("default", "sensor.replay_test")
            await asyncio.sleep(0)

            assert not ad.state.entity_exists("default", "sensor.replay_test")
            changes = []
            while not subscription.queue.empty():
                change = await subscription.get()
                if change.get("entity_id") == "sensor.replay_test":
                    changes.append(change)
            assert [change["kind"] for change in changes] == ["upsert", "upsert", "removed"]
            assert [change["value"]["state"] for change in changes[:2]] == ["first", "second"]
            assert [call.args[1]["data"]["new_state"]["state"] for call in callbacks.await_args_list] == ["first", "second"]
        finally:
            ad.state._state_feed.unsubscribe(subscription)
