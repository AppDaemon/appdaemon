"""Controlled-clock tests for bounded runtime activity aggregation."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.runtime_activity import (
    BUCKET_COUNT,
    CALLBACK_COMPLETIONS,
    CALLBACK_DISPATCHES,
    EVENTS,
    METRICS,
    STATE_CHANGES,
    STATE_EVENTS,
    STATE_UPDATES,
    RuntimeActivity,
)

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


class Clock:
    now = 1_000_000_000

    def __call__(self):
        return self.now

    def advance(self, nanoseconds):
        self.now += nanoseconds


def activity():
    clock = Clock()
    ad = MagicMock()
    ad.config.admin_delay = timedelta(seconds=1)
    ad.admin_loop.enabled.return_value = True
    ad.state.add_entity = AsyncMock()
    ad.state.set_state = AsyncMock()
    return RuntimeActivity(ad, clock), clock


async def test_partial_window_boundary_and_idle_decay():
    metrics, clock = activity()
    await metrics.initialize()
    metrics.record(EVENTS)
    metrics.record(EVENTS)
    clock.advance(500_000_000)
    totals, counts, duration = metrics.snapshot()
    assert totals[EVENTS] == 2 and counts[EVENTS] / duration == 4
    clock.advance(9_550_000_000)
    assert metrics.snapshot()[1][EVENTS] == 2  # Boundary bucket is retained for up to 100 ms.
    clock.advance(50_000_000)
    totals, counts, duration = metrics.snapshot()
    assert duration == 10 and counts[EVENTS] == 0 and totals[EVENTS] == 2
    clock.advance(100_000_000_000)
    assert metrics.snapshot()[1][EVENTS] == 0


async def test_initialized_and_disabled_sensors_are_not_zero_rates():
    metrics, clock = activity()
    await metrics.initialize()
    calls = metrics.AD.state.add_entity.await_args_list
    assert all(call.args[2] is None for call in calls)
    assert all(call.args[3]["collection_status"] == "initializing" for call in calls)
    await metrics.publish()
    rate = next(call for call in metrics.AD.state.set_state.await_args_list if call.args[2] == "sensor.activity_events_per_second")
    assert rate.kwargs["state"] is None
    assert rate.kwargs["attributes"]["partial_window"] is True
    clock.advance(1_000_000_000)
    metrics.record(EVENTS)
    await metrics.publish()
    rate = [call for call in metrics.AD.state.set_state.await_args_list if call.args[2] == "sensor.activity_events_per_second"][-1]
    assert rate.kwargs["state"] == 1

    disabled, _ = activity()
    disabled.AD.admin_loop.enabled.return_value = False
    await disabled.initialize()
    disabled.record(EVENTS)
    await disabled.publish()
    assert disabled.snapshot()[0][EVENTS] == 0
    disabled.AD.state.set_state.assert_not_awaited()
    assert all(call.args[3]["collection_status"] == "disabled" for call in disabled.AD.state.add_entity.await_args_list)


async def test_state_event_counter_and_rate_use_the_existing_window():
    metrics, clock = activity()
    await metrics.initialize()
    metrics.record(STATE_EVENTS)
    metrics.record(STATE_EVENTS)
    clock.advance(1_000_000_000)
    await metrics.publish()
    published = {call.args[2]: call.kwargs for call in metrics.AD.state.set_state.await_args_list}
    assert published["sensor.activity_state_events_total"]["state"] == 2
    assert published["sensor.activity_state_events_per_second"]["state"] == 2
    assert published["sensor.activity_state_events_per_second"]["attributes"]["window_seconds"] == 1


async def test_state_comparisons_and_thread_safe_bounded_storage():
    metrics, clock = activity()
    await metrics.initialize()
    metrics.record_state({"state": "on", "attributes": {"x": 1}}, {"state": "on", "attributes": {"x": 2}})
    metrics.record_state({"state": "on"}, {"state": "off"})
    metrics.record_state({"state": "off"}, {"state": "off"})
    totals, _, _ = metrics.snapshot()
    assert totals[STATE_UPDATES] == 2 and totals[STATE_CHANGES] == 1

    def writer():
        for _ in range(2000):
            metrics.record(EVENTS)

    await asyncio.gather(*(asyncio.to_thread(writer) for _ in range(8)))
    assert metrics.snapshot()[0][EVENTS] == 16000
    for _ in range(BUCKET_COUNT * 3):
        clock.advance(100_000_000)
        metrics.record(EVENTS)
    assert len(metrics.buckets) == len(metrics.bucket_ids) == BUCKET_COUNT
    assert sum(len(bucket) for bucket in metrics.buckets) == BUCKET_COUNT * len(METRICS)


async def test_comparison_error_marks_collection_degraded():
    class BadEquality:
        def __ne__(self, other):
            raise ValueError("uncomparable")

    metrics, clock = activity()
    await metrics.initialize()
    metrics.record_state({"state": BadEquality()}, {"state": 1})
    metrics.logger.exception.assert_called_once()
    clock.advance(1_000_000_000)
    await metrics.publish()
    assert all(call.kwargs["attributes"]["collection_status"] == "degraded" for call in metrics.AD.state.set_state.await_args_list)


async def test_callback_totals_match_rates_and_survive_bucket_eviction():
    metrics, clock = activity()
    await metrics.initialize()
    metrics.record(CALLBACK_DISPATCHES)
    metrics.record(CALLBACK_DISPATCHES)
    metrics.record(CALLBACK_COMPLETIONS)
    clock.advance(1_000_000_000)
    await metrics.publish()
    published = {call.args[2]: call.kwargs for call in metrics.AD.state.set_state.await_args_list}
    for metric, expected in (("callback_dispatches", 2), ("callback_completions", 1)):
        total = published[f"sensor.activity_{metric}_total"]
        rate = published[f"sensor.activity_{metric}_per_second"]
        assert total["state"] == expected
        assert rate["state"] == expected
        assert total["attributes"]["last_sampled"] == rate["attributes"]["last_sampled"]

    clock.advance(10_100_000_000)
    metrics.record(EVENTS)
    await metrics.publish()
    published = {call.args[2]: call.kwargs["state"] for call in metrics.AD.state.set_state.await_args_list}
    assert published["sensor.activity_callback_dispatches_total"] == 2
    assert published["sensor.activity_callback_completions_total"] == 1
    assert published["sensor.activity_callback_dispatches_per_second"] == 0
    assert published["sensor.activity_callback_completions_per_second"] == 0


async def test_evicted_bucket_totals_survive_multiple_wraps_and_delayed_sampling():
    metrics, clock = activity()
    await metrics.initialize()
    expected = [0] * len(METRICS)
    for step in range(BUCKET_COUNT * 4):
        metric = step % len(METRICS)
        metrics.record(metric)
        expected[metric] += 1
        clock.advance(100_000_000)
    clock.advance(30_000_000_000)
    totals, counts, _ = metrics.snapshot()
    assert totals == expected
    assert counts == [0] * len(METRICS)


async def test_concurrent_recording_across_bucket_evictions():
    class TickClock:
        now = 0

        def __call__(self):
            self.now += 100_000_000
            return self.now

    metrics, _ = activity()
    metrics.clock = TickClock()
    await metrics.initialize()

    def writer():
        for _ in range(2000):
            metrics.record(EVENTS)

    await asyncio.gather(*(asyncio.to_thread(writer) for _ in range(8)))
    assert metrics.snapshot()[0][EVENTS] == 16000
    assert len(metrics.buckets) == BUCKET_COUNT
