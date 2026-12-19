import asyncio

import pytest
from appdaemon.app_management import ManagedObject

from tests.conftest import ConfiguredAppDaemonFunc


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("run_in", (60,)),
        ("run_every", ("now", 60)),
        ("run_at", ("23:59:59",)),
        ("run_at", ("sunset",)),
        ("run_at_sunrise", ()),
        ("run_at_sunset", ()),
        ("run_daily", ("sunrise",)),
        ("run_daily", ("23:59:59",)),
    ],
)
async def test_scheduler_callback_constraints_and_kwargs(
    configured_appdaemon: ConfiguredAppDaemonFunc, method: str, args: tuple
) -> None:
    app_name = "constraint_scheduler"
    app_cfgs = {
        app_name: {"module": "scheduler_test_app", "class": "ConstraintSchedulerTestApp"}
    }
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        managed = ad.app_management.objects[app_name]
        assert isinstance(managed, ManagedObject)
        app = managed.object
        schedule = getattr(app, method)
        callback_kwargs = {
            "constrain_input_boolean": "input_boolean.scheduler_test",
            "message": "payload",
            "kwargs": "ordinary keyword",
            "callback_kwargs": "ordinary keyword too",
        }
        if method == "run_at" and args == ("sunset",):
            callback_kwargs.update({"offset": "callback offset", "repeat": "callback repeat"})
        if method in ("run_daily", "run_every"):
            callback_kwargs["type_"] = "daily" if method == "run_every" else "custom"
            callback_kwargs["schedule_type"] = "callback value"

        handle = await schedule(app.scheduled_callback, *args, **callback_kwargs)
        entry = ad.sched.schedule[app_name][handle]
        assert entry["kwargs"]["constrain_input_boolean"] == callback_kwargs["constrain_input_boolean"]
        assert entry["kwargs"]["message"] == "payload"
        await ad.sched.exec_schedule(app_name, entry, handle)
        assert not app.execute_event.is_set()

        await app.set_state("input_boolean.scheduler_test", state="on")
        handle = await schedule(app.scheduled_callback, *args, **callback_kwargs)
        entry = ad.sched.schedule[app_name][handle]
        await ad.sched.exec_schedule(app_name, entry, handle)
        await asyncio.wait_for(app.execute_event.wait(), timeout=1)
        assert app.callback_kwargs["message"] == "payload"
        assert app.callback_kwargs["kwargs"] == "ordinary keyword"
        assert app.callback_kwargs["callback_kwargs"] == "ordinary keyword too"
        assert "constrain_input_boolean" not in app.callback_kwargs
        if method in ("run_daily", "run_every"):
            assert app.callback_kwargs["type_"] == callback_kwargs["type_"]
            assert app.callback_kwargs["schedule_type"] == callback_kwargs["schedule_type"]
        if method == "run_at" and args == ("sunset",):
            assert app.callback_kwargs["offset"] == "callback offset"
            assert app.callback_kwargs["repeat"] == "callback repeat"
