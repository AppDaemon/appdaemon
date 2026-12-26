import asyncio
import logging
from datetime import datetime, time, timedelta

import pytest
import pytz

from tests.conftest import ConfiguredAppDaemonFunc

logger = logging.getLogger("AppDaemon._test")

@pytest.mark.ci
@pytest.mark.functional
class TestRunDaily:
    app_name: str = "test_run_daily"
    register_delay: float = 0.1

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("time_input", ["12:34:56.789", time(12, 34, 56, 789000)])
    async def test_run_daily(self, time_input: str | time, configured_appdaemon: ConfiguredAppDaemonFunc):
        """Test run_daily scheduling."""
        app_cfgs = {
            self.app_name: {
                "module": "scheduler_test_app",
                "class": "TestSchedulerRunDaily",
                "time": time_input,
            }
        }
        async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
            await ad.utility.app_update_event.wait()
            match ad.sched.schedule.get(self.app_name):
                case None:
                    pytest.fail("No schedule found for the app")
                case dict(entries):
                    # Don't really care about the keys (callback handles) here
                    for entry in entries.values():
                        match entry:
                            case {"timestamp": timestamp, "repeat": True, "interval": interval}:
                                assert interval == timedelta(days=1)
                                assert timestamp.astimezone(ad.tz).time() == time(12, 34, 56, 789000)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_run_sunrise_offset(self, configured_appdaemon: ConfiguredAppDaemonFunc):
        """Test run_daily scheduling."""
        app_cfgs = {
            self.app_name: {
                "module": "scheduler_test_app",
                "class": "TestSchedulerRunDaily",
                "time": "sunrise - 1 hour",
            }
        }
        async with configured_appdaemon(
            app_cfgs=app_cfgs,
            loggers=[self.app_name],
        ) as (ad, caplog):
            await ad.utility.app_update_event.wait()
            match ad.sched.schedule.get(self.app_name):
                case None:
                    pytest.fail("No schedule found for the app")
                case dict(entries):
                    for entry in entries.values():
                        match entry:
                            case {"type": "next_rising", "repeat": True, "timestamp": timestamp, "offset": offset}:
                                assert offset == timedelta(hours=-1)
                                now = await ad.sched.get_now()
                                today_sunrise = await ad.sched.todays_sunrise()
                                expected = today_sunrise + offset
                                if expected < now:
                                    expected = await ad.sched.todays_sunrise(days_offset=1) + offset
                                assert timestamp.astimezone(ad.tz) == expected.astimezone(ad.tz)
                                break
                    else:
                        assert False, "No matching entry found"

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize(
        ("tz_name", "start_local", "target_time", "expected_dates", "expected_dst_offsets"),
        [
            pytest.param(
                "Europe/London",
                datetime(2026, 10, 23, 0, 0, 0),
                "18:00:00",
                [
                    datetime(2026, 10, 24, 18, 0, 0),
                    datetime(2026, 10, 25, 18, 0, 0),
                    datetime(2026, 10, 26, 18, 0, 0),
                ],
                [timedelta(hours=1), timedelta(0), timedelta(0)],
                id="fall-back-europe-london",
            ),
            pytest.param(
                "America/New_York",
                datetime(2026, 3, 6, 0, 0, 0),
                "07:00:00",
                [
                    datetime(2026, 3, 7, 7, 0, 0),
                    datetime(2026, 3, 8, 7, 0, 0),
                    datetime(2026, 3, 9, 7, 0, 0),
                ],
                [timedelta(0), timedelta(hours=1), timedelta(hours=1)],
                id="spring-forward-america-new-york",
            ),
        ],
    )
    async def test_run_daily_across_dst_transition(
        self,
        tz_name: str,
        start_local: datetime,
        target_time: str,
        expected_dates: list[datetime],
        expected_dst_offsets: list[timedelta],
        configured_appdaemon: ConfiguredAppDaemonFunc,
    ):
        """End-to-end test verifying run_daily callbacks actually fire at local wall-clock time across DST."""
        tz = pytz.timezone(tz_name)
        app_cfgs = {
            self.app_name: {
                "module": "scheduler_test_app",
                "class": "AsyncRunDailyTestApp",
                "time": target_time,
                "end_date": expected_dates[-1].date().isoformat(),
            }
        }
        extra_ad_cfg = {
            "time_zone": tz_name,
            "starttime": tz.localize(start_local),
            "timewarp": 8640,
        }

        async with configured_appdaemon(
            app_cfgs=app_cfgs,
            extra_ad_cfg=extra_ad_cfg,
            loggers=[self.app_name, "_scheduler"],
        ) as (ad, caplog):
            await ad.utility.app_update_event.wait()
            app = ad.app_management.objects[self.app_name].object
            await asyncio.wait_for(app.done_event.wait(), timeout=60.0)
            fired_times = list(app.fired_times)

        fired_dates = [dt.date() for dt in fired_times]
        assert len(fired_dates) == len(set(fired_dates)), f"Duplicate firings on the same date: {fired_times}"

        by_date = {dt.date(): dt for dt in fired_times}
        for expected_naive, expected_dst in zip(expected_dates, expected_dst_offsets, strict=True):
            assert expected_naive.date() in by_date, f"Missing firing on {expected_naive.date()}: {fired_times}"
            actual = by_date[expected_naive.date()]
            assert actual.dst() == expected_dst
            actual_naive = actual.replace(tzinfo=None)
            # Never fire early (e.g., 1h early on fall-back) or drift by a DST offset (e.g., 1h late on spring-forward);
            # allow modest positive overshoot for timewarp wake-up jitter under heavy CI load.
            assert timedelta(0) <= (actual_naive - expected_naive) < timedelta(minutes=30)

        assert any(r.msg == "Daylight Savings Time transition detected" for r in caplog.records)
