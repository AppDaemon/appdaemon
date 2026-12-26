import asyncio
from datetime import date, datetime, timedelta

import pytest
import pytz
from appdaemon.app_management import ManagedObject

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "constraint_scheduler"
APP_CFGS = {APP_NAME: {"module": "scheduler_test_app", "class": "ConstraintSchedulerTestApp"}}


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("sun", "start_local"),
    [
        # Sunrise is at 05:24 and sunset at 20:29 on this day
        ("sunrise", datetime(2026, 6, 15, 5, 10)),
        ("sunset", datetime(2026, 6, 15, 20, 15)),
    ],
)
async def test_negative_sun_offset_already_passed(
    configured_appdaemon: ConfiguredAppDaemonFunc, sun: str, start_local: datetime
) -> None:
    """If the time is over but the sun event isn't, the callback runs tomorrow and not right away."""
    extra_ad_cfg = {
        "starttime": pytz.timezone("America/New_York").localize(start_local),
        "timewarp": 2,  # starttime is only used for time travel
    }
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg=extra_ad_cfg) as (ad, _):
        await ad.utility.app_update_event.wait()
        managed = ad.app_management.objects[APP_NAME]
        assert isinstance(managed, ManagedObject)
        app = managed.object

        handles = [
            await getattr(app, f"run_at_{sun}")(app.scheduled_callback, offset=-1800),
            await app.run_at(app.scheduled_callback, f"{sun} - 00:30:00"),
            await app.run_once(app.scheduled_callback, f"{sun} - 00:30:00"),
            await app.run_daily(app.scheduled_callback, f"{sun} - 00:30:00"),
        ]
        await asyncio.sleep(0.1)
        assert not app.execute_event.is_set()

        tomorrow = getattr(ad.sched.location, sun)(date=date(2026, 6, 16), local=True)
        for handle in handles:
            assert ad.sched.schedule[APP_NAME][handle]["timestamp"] == tomorrow - timedelta(minutes=30)
