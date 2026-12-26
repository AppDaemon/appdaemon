import pytest
from appdaemon.app_management import ManagedObject

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "constraint_scheduler"
APP_CFGS = {APP_NAME: {"module": "scheduler_test_app", "class": "ConstraintSchedulerTestApp"}}


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("method", ["run_at", "run_once"])
@pytest.mark.parametrize("start", ["23:59:59", "sunrise", "sunset", "sunset - 00:30:00"])
async def test_run_at_runs_only_once(configured_appdaemon: ConfiguredAppDaemonFunc, method: str, start: str) -> None:
    """The callback isn't scheduled again after it ran, no matter how the start time is given."""
    async with configured_appdaemon(app_cfgs=APP_CFGS) as (ad, _):
        await ad.utility.app_update_event.wait()
        managed = ad.app_management.objects[APP_NAME]
        assert isinstance(managed, ManagedObject)
        app = managed.object

        handle = await getattr(app, method)(app.scheduled_callback, start)
        entry = ad.sched.schedule[APP_NAME][handle]
        assert not entry["repeat"]

        await ad.sched.exec_schedule(APP_NAME, entry, handle)
        assert handle not in ad.sched.schedule[APP_NAME]
