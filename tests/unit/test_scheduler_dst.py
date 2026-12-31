"""Unit tests for Scheduler DST transition handling (issue #2681)."""

from __future__ import annotations

import asyncio
import functools
import threading
from datetime import datetime, time, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
import pytz
from appdaemon.adapi import ADAPI
from appdaemon.exceptions import OffsetExceedsIntervalError
from appdaemon.scheduler import Scheduler
from appdaemon.utils.parse import convert_to_tz

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def _make_scheduler_and_api(tz_name: str, now_local: datetime) -> tuple[Scheduler, ADAPI, MagicMock]:
    """Build a real Scheduler and ADAPI backed by a minimally mocked AppDaemon in time-travel mode."""
    tz = pytz.timezone(tz_name)
    if now_local.tzinfo is None:
        now_aware = tz.localize(now_local)
    else:
        now_aware = now_local.astimezone(tz)

    ad = MagicMock()
    ad.tz = tz
    ad.latitude = 51.5074
    ad.longitude = -0.1278
    ad.real_time = False
    ad.timewarp = 0
    ad.starttime = None
    ad.endtime = None
    ad.stopping = False
    ad.http = None
    ad.main_thread_id = threading.current_thread().ident
    ad.loop = asyncio.get_running_loop()
    ad.create_task.side_effect = lambda coroutine, **kwargs: ad.loop.create_task(coroutine, name=kwargs.get("name"))
    ad.executor = None
    ad.logging = MagicMock()
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.get_error.return_value = MagicMock()
    ad.logging.get_diag.return_value = MagicMock()
    ad.threading = MagicMock()
    ad.threading.determine_thread.return_value = (False, None)
    ad.state = MagicMock()
    ad.state.add_entity = AsyncMock()
    ad.state.set_state = AsyncMock()
    ad.state.remove_entity = AsyncMock()
    ad.futures = MagicMock()

    app_obj = MagicMock()
    app_obj.id = "test-app-id"
    app_obj.retiring = False
    ad.app_management = MagicMock()
    ad.app_management.objects = {"test_app": app_obj}
    ad.app_management.capture_app_generation.side_effect = lambda name, objectid=None: objectid or app_obj.id
    ad.app_management.get_app_pin.return_value = False
    ad.app_management.get_pin_thread.return_value = None

    sched = Scheduler(ad)
    sched.now = now_aware.astimezone(pytz.utc)
    ad.sched = sched

    api = object.__new__(ADAPI)
    api.AD = ad
    api.logger = MagicMock()
    api.err = MagicMock()
    api._managed_id = app_obj.id
    api._config_model = MagicMock()
    api._config_model.name = "test_app"

    return sched, api, ad


def _dummy_cb(**kwargs) -> None:
    pass


async def _fire_and_restart(sched: Scheduler, app_name: str, handle: str) -> dict:
    """Advance scheduler clock to entry timestamp and restart the timer."""
    entry = sched.schedule[app_name][handle]
    sched.now = entry["timestamp"].astimezone(pytz.utc)
    return await sched.restart_timer(handle, entry)


@pytest.mark.asyncio(loop_scope="session")
class TestRunDailyDST:
    @pytest.mark.parametrize(
        ("tz_name", "start_now", "target_time", "expected_dates_and_elapsed"),
        [
            pytest.param(
                "Europe/London",
                datetime(2026, 10, 24, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 10, 24, 18, 0, 0), None),
                    (datetime(2026, 10, 25, 18, 0, 0), timedelta(hours=25)),
                    (datetime(2026, 10, 26, 18, 0, 0), timedelta(hours=24)),
                ],
                id="europe-london-fall-back",
            ),
            pytest.param(
                "America/New_York",
                datetime(2026, 10, 31, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 10, 31, 18, 0, 0), None),
                    (datetime(2026, 11, 1, 18, 0, 0), timedelta(hours=25)),
                    (datetime(2026, 11, 2, 18, 0, 0), timedelta(hours=24)),
                ],
                id="america-new-york-fall-back",
            ),
            pytest.param(
                "America/New_York",
                datetime(2026, 3, 7, 6, 0, 0),
                "07:00:00",
                [
                    (datetime(2026, 3, 7, 7, 0, 0), None),
                    (datetime(2026, 3, 8, 7, 0, 0), timedelta(hours=23)),
                    (datetime(2026, 3, 9, 7, 0, 0), timedelta(hours=24)),
                ],
                id="america-new-york-spring-forward",
            ),
            pytest.param(
                "Europe/London",
                datetime(2026, 3, 28, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 3, 28, 18, 0, 0), None),
                    (datetime(2026, 3, 29, 18, 0, 0), timedelta(hours=23)),
                    (datetime(2026, 3, 30, 18, 0, 0), timedelta(hours=24)),
                ],
                id="europe-london-spring-forward",
            ),
            pytest.param(
                "Australia/Sydney",
                datetime(2026, 4, 4, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 4, 4, 18, 0, 0), None),
                    (datetime(2026, 4, 5, 18, 0, 0), timedelta(hours=25)),
                    (datetime(2026, 4, 6, 18, 0, 0), timedelta(hours=24)),
                ],
                id="australia-sydney-fall-back",
            ),
            pytest.param(
                "Australia/Sydney",
                datetime(2026, 10, 3, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 10, 3, 18, 0, 0), None),
                    (datetime(2026, 10, 4, 18, 0, 0), timedelta(hours=23)),
                    (datetime(2026, 10, 5, 18, 0, 0), timedelta(hours=24)),
                ],
                id="australia-sydney-spring-forward",
            ),
            pytest.param(
                "Australia/Lord_Howe",
                datetime(2026, 4, 4, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 4, 4, 18, 0, 0), None),
                    (datetime(2026, 4, 5, 18, 0, 0), timedelta(hours=24, minutes=30)),
                    (datetime(2026, 4, 6, 18, 0, 0), timedelta(hours=24)),
                ],
                id="australia-lord-howe-30min-fall-back",
            ),
            pytest.param(
                "Australia/Lord_Howe",
                datetime(2026, 10, 3, 12, 0, 0),
                "18:00:00",
                [
                    (datetime(2026, 10, 3, 18, 0, 0), None),
                    (datetime(2026, 10, 4, 18, 0, 0), timedelta(hours=23, minutes=30)),
                    (datetime(2026, 10, 5, 18, 0, 0), timedelta(hours=24)),
                ],
                id="australia-lord-howe-30min-spring-forward",
            ),
        ],
    )
    async def test_run_daily_preserves_local_wall_clock_across_dst(
        self,
        tz_name: str,
        start_now: datetime,
        target_time: str,
        expected_dates_and_elapsed: list[tuple[datetime, timedelta | None]],
    ) -> None:
        sched, api, ad = _make_scheduler_and_api(tz_name, start_now)
        handle = await api.run_daily(_dummy_cb, target_time)

        prev_utc: datetime | None = None
        for idx, (expected_naive_local, expected_elapsed) in enumerate(expected_dates_and_elapsed):
            if idx > 0:
                await _fire_and_restart(sched, "test_app", handle)

            entry = sched.schedule["test_app"][handle]
            actual_utc = entry["timestamp"].astimezone(pytz.utc)
            actual_local = actual_utc.astimezone(ad.tz).replace(tzinfo=None)

            assert actual_local == expected_naive_local
            assert entry["interval"] == timedelta(days=1)
            assert entry["repeat"] is True
            if expected_elapsed is not None:
                assert prev_utc is not None
                assert actual_utc - prev_utc == expected_elapsed
            prev_utc = actual_utc

    async def test_run_daily_spring_forward_gap_time_recovers_next_day(self) -> None:
        """A daily schedule at 02:30 during US spring-forward must return to 02:30 the following day."""
        sched, api, ad = _make_scheduler_and_api("America/New_York", datetime(2026, 3, 7, 1, 0, 0))
        handle = await api.run_daily(_dummy_cb, time(2, 30, 0))

        # Day 1 (EST): 2026-03-07 02:30:00 EST -> 07:30 UTC
        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 3, 7, 2, 30, 0)

        # Day 2 (Spring forward day — 02:30 does not exist): resolves via ZoneInfo fold=0 to 03:30 EDT (07:30 UTC)
        await _fire_and_restart(sched, "test_app", handle)
        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(pytz.utc) == datetime(2026, 3, 8, 7, 30, 0, tzinfo=pytz.utc)
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 3, 8, 3, 30, 0)

        # Day 3 (EDT): must recover to 02:30:00 EDT (06:30 UTC), NOT remain stuck at 03:30:00
        await _fire_and_restart(sched, "test_app", handle)
        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(pytz.utc) == datetime(2026, 3, 9, 6, 30, 0, tzinfo=pytz.utc)
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 3, 9, 2, 30, 0)

    async def test_run_daily_spring_forward_gap_pytz_datetime_recovers_next_day(self) -> None:
        """A pytz-localized datetime inside a spring-forward gap preserves its 02:30 wall-clock time on subsequent days."""
        sched, api, ad = _make_scheduler_and_api("America/New_York", datetime(2026, 3, 8, 1, 0, 0))
        gap_start = ad.tz.localize(datetime(2026, 3, 8, 2, 30, 0))
        handle = await api.run_daily(_dummy_cb, gap_start)

        # Day 1 preserves the exact UTC instant of the localized gap datetime (07:30 UTC / 03:30 EDT)
        day1_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day1_utc == datetime(2026, 3, 8, 7, 30, 0, tzinfo=pytz.utc)

        # Day 2 recovers to 02:30:00 EDT (06:30 UTC) instead of drifting to 03:30:00
        await _fire_and_restart(sched, "test_app", handle)
        day2_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day2_utc == datetime(2026, 3, 9, 6, 30, 0, tzinfo=pytz.utc)
        assert day2_utc.astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 3, 9, 2, 30, 0)

    async def test_run_daily_registered_on_spring_forward_morning_before_gap_recovers(self) -> None:
        """Registering run_daily for 02:30 on spring-forward morning preserves 02:30 for subsequent days."""
        sched, api, ad = _make_scheduler_and_api("America/New_York", datetime(2026, 3, 8, 1, 0, 0))
        handle = await api.run_daily(_dummy_cb, "02:30:00")

        # Day 1 (gap day): resolves via ZoneInfo fold=0 to 07:30 UTC (03:30 EDT)
        day1_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day1_utc == datetime(2026, 3, 8, 7, 30, 0, tzinfo=pytz.utc)

        # Day 2: recovers to 02:30:00 EDT (06:30 UTC)
        await _fire_and_restart(sched, "test_app", handle)
        day2_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day2_utc == datetime(2026, 3, 9, 6, 30, 0, tzinfo=pytz.utc)
        assert day2_utc.astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 3, 9, 2, 30, 0)

    async def test_run_daily_fall_back_ambiguous_time_fires_once_per_day(self) -> None:
        """A daily schedule at 01:30 during US fall-back fires once on transition day and at 01:30 EST next day."""
        sched, api, ad = _make_scheduler_and_api("America/New_York", datetime(2026, 10, 31, 0, 30, 0))
        handle = await api.run_daily(_dummy_cb, time(1, 30, 0))

        # Day 1 (EDT): 2026-10-31 01:30:00 EDT -> 05:30 UTC
        day1_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day1_utc == datetime(2026, 10, 31, 5, 30, 0, tzinfo=pytz.utc)

        # Day 2 (Fall-back day): 2026-11-01 01:30:00 EDT (first occurrence, fold=0) -> 05:30 UTC
        await _fire_and_restart(sched, "test_app", handle)
        day2_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day2_utc == datetime(2026, 11, 1, 5, 30, 0, tzinfo=pytz.utc)
        assert day2_utc - day1_utc == timedelta(hours=24)

        # Day 3 (EST): 2026-11-02 01:30:00 EST -> 06:30 UTC (25h after day 2; did not fire twice on Nov 1)
        await _fire_and_restart(sched, "test_app", handle)
        day3_utc = sched.schedule["test_app"][handle]["timestamp"].astimezone(pytz.utc)
        assert day3_utc == datetime(2026, 11, 2, 6, 30, 0, tzinfo=pytz.utc)
        assert day3_utc - day2_utc == timedelta(hours=25)
        assert day3_utc.astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 11, 2, 1, 30, 0)

    async def test_run_daily_registered_after_time_on_dst_eve_crosses_transition(self) -> None:
        """Registering run_daily after today's target time on DST eve stays aligned after crossing DST."""
        sched, api, ad = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 19, 0, 0))
        # 00:30 on Oct 25 is still BST (transition is at 02:00 BST -> 01:00 GMT)
        handle = await api.run_daily(_dummy_cb, "00:30:00")

        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(pytz.utc) == datetime(2026, 10, 24, 23, 30, 0, tzinfo=pytz.utc)
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 25, 0, 30, 0)

        # Restarting crosses the 02:00 BST -> 01:00 GMT transition; next run must be 00:30 GMT (25h later)
        await _fire_and_restart(sched, "test_app", handle)
        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(pytz.utc) == datetime(2026, 10, 26, 0, 30, 0, tzinfo=pytz.utc)
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 26, 0, 30, 0)

    async def test_run_daily_with_random_offset_preserves_local_basetime_across_dst(self) -> None:
        """Random offsets apply around the DST-adjusted local basetime without drifting."""
        sched, api, ad = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 12, 0, 0))
        handle = await api.run_daily(_dummy_cb, "18:00:00", random_start=-1800, random_end=1800)

        entry = sched.schedule["test_app"][handle]
        assert entry["basetime"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 24, 18, 0, 0)
        assert entry["basetime"] - timedelta(minutes=30) <= entry["timestamp"] <= entry["basetime"] + timedelta(minutes=30)

        await _fire_and_restart(sched, "test_app", handle)
        entry = sched.schedule["test_app"][handle]
        assert entry["basetime"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 25, 18, 0, 0)
        assert entry["basetime"].astimezone(pytz.utc) == datetime(2026, 10, 25, 18, 0, 0, tzinfo=pytz.utc)
        assert entry["basetime"] - timedelta(minutes=30) <= entry["timestamp"] <= entry["basetime"] + timedelta(minutes=30)

    async def test_reset_timer_on_run_daily_across_dst(self) -> None:
        """reset_timer on a run_daily timer re-anchors to current local wall-clock time across DST."""
        sched, api, ad = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 9, 0, 0))
        handle = await api.run_daily(_dummy_cb, "10:00:00")

        # Advance time to 2026-10-24 15:30:00 BST (14:30 UTC) and reset timer
        sched.now = ad.tz.localize(datetime(2026, 10, 24, 15, 30, 0)).astimezone(pytz.utc)
        reset_ok = await sched.reset_timer("test_app", handle)
        assert reset_ok is True

        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(pytz.utc) == datetime(2026, 10, 25, 15, 30, 0, tzinfo=pytz.utc)
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 25, 15, 30, 0)

    async def test_run_daily_vs_run_every_across_dst(self) -> None:
        """run_daily preserves local wall-clock time across DST while run_every keeps fixed UTC elapsed intervals."""
        sched, api, ad = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 12, 0, 0))
        daily_handle = await api.run_daily(_dummy_cb, "18:00:00")
        every_handle = await api.run_every(_dummy_cb, "18:00:00", timedelta(days=1))

        # Day 1 (BST): both fire at 18:00 BST (17:00 UTC)
        assert sched.schedule["test_app"][daily_handle]["timestamp"].astimezone(pytz.utc) == datetime(2026, 10, 24, 17, 0, 0, tzinfo=pytz.utc)
        assert sched.schedule["test_app"][every_handle]["timestamp"].astimezone(pytz.utc) == datetime(2026, 10, 24, 17, 0, 0, tzinfo=pytz.utc)

        # Day 2 (GMT): run_daily stays at 18:00 GMT (25h); run_every stays at 17:00 GMT (24h UTC)
        await _fire_and_restart(sched, "test_app", daily_handle)
        await _fire_and_restart(sched, "test_app", every_handle)
        daily_day2 = sched.schedule["test_app"][daily_handle]["timestamp"].astimezone(pytz.utc)
        every_day2 = sched.schedule["test_app"][every_handle]["timestamp"].astimezone(pytz.utc)
        assert daily_day2 == datetime(2026, 10, 25, 18, 0, 0, tzinfo=pytz.utc)
        assert daily_day2.astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 25, 18, 0, 0)
        assert every_day2 == datetime(2026, 10, 25, 17, 0, 0, tzinfo=pytz.utc)

    @pytest.mark.parametrize(
        ("start", "start_now"),
        [
            pytest.param("now", datetime(2026, 10, 23, 15, 45, 0), id="now"),
            pytest.param("immediate", datetime(2026, 10, 24, 15, 45, 0), id="immediate"),
        ],
    )
    async def test_run_daily_now_and_immediate_preserve_local_time_across_dst(
        self,
        start: str,
        start_now: datetime,
    ) -> None:
        """run_daily with start='now' or 'immediate' preserves local wall-clock time across DST."""
        sched, api, ad = _make_scheduler_and_api("Europe/London", start_now)
        handle = await api.run_daily(_dummy_cb, start)

        # Day 1 (BST): 2026-10-24 15:45:00 BST (14:45 UTC)
        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 24, 15, 45, 0)

        # Day 2 (GMT): 2026-10-25 15:45:00 GMT (15:45 UTC)
        await _fire_and_restart(sched, "test_app", handle)
        entry = sched.schedule["test_app"][handle]
        assert entry["timestamp"].astimezone(pytz.utc) == datetime(2026, 10, 25, 15, 45, 0, tzinfo=pytz.utc)
        assert entry["timestamp"].astimezone(ad.tz).replace(tzinfo=None) == datetime(2026, 10, 25, 15, 45, 0)

    async def test_run_daily_with_partial_callback_and_metadata_compat(self) -> None:
        """run_daily supports functools.partial callbacks and preserves info_timer/get_scheduler_entries compatibility."""
        sched, api, _ = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 12, 0, 0))
        partial_cb = functools.partial(_dummy_cb, flag=True)
        handle = await api.run_daily(partial_cb, "18:00:00")

        info = await sched.info_timer(handle, "test_app")
        assert info is not None
        exec_dt, interval, _ = info
        assert exec_dt == datetime(2026, 10, 24, 18, 0, 0)
        assert interval == timedelta(days=1)

        entries = await sched.get_scheduler_entries()
        assert entries["test_app"][handle]["type"] == "daily"
        assert entries["test_app"][handle]["interval"] == "1 day, 0:00:00"

    async def test_run_daily_offset_validation_uses_daily_event_type(self) -> None:
        """run_daily rejects random ranges >= 1 day via the 'daily' offset validation branch."""
        _, api, _ = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 12, 0, 0))
        with pytest.raises(OffsetExceedsIntervalError) as exc_info:
            await api.run_daily(_dummy_cb, "18:00:00", random_start=0, random_end=timedelta(days=1))
        assert exc_info.value.event_type == "daily"

    async def test_periodic_type_kwarg_does_not_collide_with_schedule_type(self) -> None:
        """Passing type_ as a user callback kwarg does not collide with internal schedule type."""
        sched, api, _ = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 12, 0, 0))
        daily_handle = await api.run_daily(_dummy_cb, "18:00:00", type_="custom")
        every_handle = await api.run_every(_dummy_cb, "18:00:00", timedelta(days=1), type_="daily")

        daily_entry = sched.schedule["test_app"][daily_handle]
        assert daily_entry["type"] == "daily"
        assert daily_entry["kwargs"] == {"type_": "custom"}

        every_entry = sched.schedule["test_app"][every_handle]
        assert every_entry["type"] is None
        assert every_entry["kwargs"] == {"type_": "daily"}

    async def test_restart_timer_daily_missing_local_basetime_raises(self) -> None:
        """A malformed daily entry missing local_basetime raises ValueError rather than drifting silently."""
        sched, api, _ = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 12, 0, 0))
        handle = await api.run_daily(_dummy_cb, "18:00:00")
        entry = sched.schedule["test_app"][handle]
        entry["local_basetime"] = None

        with pytest.raises(ValueError, match="Malformed daily scheduler args"):
            await sched.restart_timer(handle, entry)


class TestConvertToTz:
    def test_convert_to_tz_preserves_pytz_gap_fold_and_converts_other_zones(self) -> None:
        """convert_to_tz preserves wall-clock time/fold for same-zone pytz datetimes and converts other zones."""
        ny_pytz = pytz.timezone("America/New_York")
        ny_zi = ZoneInfo("America/New_York")

        # Spring-forward gap (is_dst=False -> fold=0, UTC 07:30, keeps 02:30 wall clock)
        gap_false = ny_pytz.localize(datetime(2026, 3, 8, 2, 30, 0), is_dst=False)
        res_gap_false = convert_to_tz(gap_false, ny_pytz)
        assert res_gap_false.tzinfo == ny_zi
        assert res_gap_false.replace(tzinfo=None) == datetime(2026, 3, 8, 2, 30, 0)
        assert res_gap_false.fold == 0
        assert res_gap_false.astimezone(pytz.utc) == gap_false.astimezone(pytz.utc)

        # Fall-back ambiguous second occurrence (is_dst=False -> fold=1, UTC 06:30)
        ambig_est = ny_pytz.localize(datetime(2026, 11, 1, 1, 30, 0), is_dst=False)
        res_ambig = convert_to_tz(ambig_est, ny_pytz)
        assert res_ambig.tzinfo == ny_zi
        assert res_ambig.replace(tzinfo=None) == datetime(2026, 11, 1, 1, 30, 0)
        assert res_ambig.fold == 1
        assert res_ambig.astimezone(pytz.utc) == ambig_est.astimezone(pytz.utc)

        # Different timezone (UTC -> America/New_York)
        utc_dt = datetime(2026, 10, 24, 17, 0, 0, tzinfo=pytz.utc)
        res_utc = convert_to_tz(utc_dt, ny_pytz)
        assert res_utc.tzinfo == ny_zi
        assert res_utc.replace(tzinfo=None) == datetime(2026, 10, 24, 13, 0, 0)


@pytest.mark.asyncio(loop_scope="session")
class TestSchedulerTimeTravelGetNow:
    async def test_get_now_respects_timezone_in_time_travel_mode(self) -> None:
        """Scheduler.get_now(tz) converts self.now to the requested timezone when not in realtime mode."""
        sched, _, ad = _make_scheduler_and_api("Europe/London", datetime(2026, 10, 24, 18, 0, 0))

        # Default (None) -> configured local timezone (BST, UTC+1)
        now_default = await sched.get_now()
        assert now_default.utcoffset() == timedelta(hours=1)
        assert now_default.replace(tzinfo=None) == datetime(2026, 10, 24, 18, 0, 0)

        # Explicit AD.tz
        now_local = await sched.get_now(ad.tz)
        assert now_local.utcoffset() == timedelta(hours=1)
        assert now_local.dst() == timedelta(hours=1)

        # Explicit UTC
        now_utc = await sched.get_now(pytz.utc)
        assert now_utc.utcoffset() == timedelta(0)
        assert now_utc.replace(tzinfo=None) == datetime(2026, 10, 24, 17, 0, 0)

        # String timezone name
        now_ny = await sched.get_now("America/New_York")
        assert now_ny.utcoffset() == timedelta(hours=-4)
        assert now_ny.replace(tzinfo=None) == datetime(2026, 10, 24, 13, 0, 0)
