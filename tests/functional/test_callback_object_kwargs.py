import asyncio
import copy
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


class CustomList(list):
    pass


@pytest.mark.parametrize("kind", ["state", "event", "log", "scheduler"])
@pytest.mark.parametrize("async_callback", [False, True])
async def test_callback_kwargs_accept_objects(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    async_callback: bool,
) -> None:
    app_name = "object_kwargs_app"
    async with configured_appdaemon(
        app_cfgs={app_name: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        app = ad.app_management.objects[app_name].object
        await app.set_state("sensor.object_kwargs", state="off", check_existence=False)
        lock = threading.RLock()
        nested = {"lock": lock, "items": [app, 0, False]}
        special = CustomList([lock])
        cycle = []
        cycle.append(cycle)
        callback_kwargs = {"payload": app, "nested": nested, "cycle": cycle, "special": special, "number": 0}
        loop = asyncio.get_running_loop()
        received = loop.create_future()

        def capture(kwargs):
            if not received.done():
                received.set_result(kwargs)

        def sync_cb(*args, **kwargs):
            loop.call_soon_threadsafe(capture, kwargs)

        async def async_cb(*args, **kwargs):
            capture(kwargs)

        callback = async_cb if async_callback else sync_cb
        http = SimpleNamespace(
            stream=SimpleNamespace(handlers={"client": object()}),
            stream_update=AsyncMock(),
        )
        with monkeypatch.context() as patch:
            patch.setattr(ad, "http", http)
            if kind == "state":
                handle = await app.listen_state(callback, "sensor.object_kwargs", **callback_kwargs)
            elif kind == "event":
                handle = await app.listen_event(callback, "OBJECT_KWARGS", **callback_kwargs)
            elif kind == "log":
                handles = await app.listen_log(callback, level="CRITICAL", **callback_kwargs)
                handle = handles[0]
            else:
                handle = await app.run_in(callback, 60, **callback_kwargs)

            if kind == "scheduler":
                stored_kwargs = ad.sched.schedule[app_name][handle]["kwargs"]
            else:
                stored_kwargs = ad.callbacks.callbacks[app_name][handle]["kwargs"]
            assert stored_kwargs["payload"] is app
            assert stored_kwargs["nested"]["lock"] is lock
            if kind == "state":
                assert (await app.info_listen_state(handle))[-1]["payload"] is app
            elif kind == "event":
                assert (await app.info_listen_event(handle))[-1]["payload"] is app
            elif kind == "scheduler":
                assert (await app.info_timer(handle))[-1]["payload"] is app

            entity = f"{kind}_callback.{handle}"
            metadata = await ad.state.get_state(app_name, "admin", entity, attribute="all")
            copy.deepcopy(metadata)
            json.dumps(metadata)
            assert metadata["attributes"]["kwargs"]["number"] == 0
            assert metadata["attributes"]["kwargs"]["nested"]["items"][1:] == [0, False]
            assert metadata["attributes"]["kwargs"]["cycle"] == ["<recursive>"]

            if kind == "state":
                await app.set_state("sensor.object_kwargs", state="on", check_existence=False)
            elif kind == "event":
                await app.fire_event("OBJECT_KWARGS")
            elif kind == "log":
                await ad.logging.process_log_callbacks(
                    "admin",
                    {"data": {"app_name": "other", "ts": "now", "level": "CRITICAL", "log_type": "main_log", "message": "test"}},
                )
            else:
                await ad.sched.exec_schedule(app_name, ad.sched.schedule[app_name][handle], handle)

            kwargs = await asyncio.wait_for(received, timeout=1)
            assert kwargs["payload"] is app
            assert kwargs["nested"]["lock"] is lock
            assert kwargs["nested"]["items"][0] is app
            assert kwargs["special"] is special
            assert kwargs["number"] == 0
            assert kwargs["cycle"][0] is kwargs["cycle"]
            await asyncio.sleep(0)
            assert any(call.args[1]["event_type"] == "__AD_ENTITY_ADDED" for call in http.stream_update.await_args_list)


@pytest.mark.parametrize("immediate", [False, True])
async def test_duration_listener_preserves_object_kwargs(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    immediate: bool,
) -> None:
    app_name = "object_kwargs_duration_app"
    async with configured_appdaemon(
        app_cfgs={app_name: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        app = ad.app_management.objects[app_name].object
        await app.set_state("sensor.object_duration", state="on" if immediate else "off", check_existence=False)
        received = asyncio.get_running_loop().create_future()
        scheduled = asyncio.Event()
        original_insert = ad.sched.insert_schedule

        async def track_insert(*args, **kwargs):
            handle = await original_insert(*args, **kwargs)
            scheduled.set()
            return handle

        async def callback(*args, **kwargs):
            received.set_result(kwargs)

        monkeypatch.setattr(ad.sched, "insert_schedule", track_insert)
        handle = await app.listen_state(
            callback, "sensor.object_duration", new="on", duration=60, immediate=immediate, payload=app
        )
        if not immediate:
            await app.set_state("sensor.object_duration", state="on", check_existence=False)
        await asyncio.wait_for(scheduled.wait(), timeout=1)
        timer = ad.callbacks.callbacks[app_name][handle]["kwargs"]["__duration"]
        metadata = await ad.state.get_state(app_name, "admin", f"scheduler_callback.{timer}", attribute="all")
        json.dumps(metadata)
        await ad.sched.exec_schedule(app_name, ad.sched.schedule[app_name][timer], timer)
        assert (await asyncio.wait_for(received, timeout=1))["payload"] is app
