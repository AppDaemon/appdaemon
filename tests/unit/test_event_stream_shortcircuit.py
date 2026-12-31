"""Regression tests for the /stream short-circuit in Events.process_event.

When no clients are subscribed to /stream the deepcopy + stream_update
work is pure waste — ADStream.process_event already returns immediately
when ``handlers`` is empty. The fix returns before the deepcopy runs.
"""

import logging
from datetime import datetime, timezone
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.appdaemon import AppDaemon
from appdaemon.events import Events, _InstrumentationStateEvent, _StateWrittenEvent
from appdaemon.http import HTTP
from appdaemon.runtime_activity import STATE_EVENTS
from appdaemon.thread_async import ThreadAsync

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
    pytest.mark.asyncio,
]


def _make_events(handlers):
    """Build a minimally-mocked Events with a fake http.stream.handlers."""
    ad = MagicMock()
    ad.stopping = False
    ad.sched = None
    ad.apps_enabled = False
    ad.logging = MagicMock()
    ad.logging.get_child.return_value = MagicMock()
    ad.logging.has_log_callback = AsyncMock(return_value=False)
    ad.http = MagicMock()
    ad.http.stream.handlers = handlers
    ad.http.stream_update = AsyncMock()
    ad.state = MagicMock()
    ad.state.set_state_simple = MagicMock()
    ad.state.process_state_callbacks = AsyncMock()
    return Events(ad), ad


def _state_changed_event():
    return {
        "event_type": "state_changed",
        "data": {
            "entity_id": "sensor.x",
            "new_state": {"state": "on"},
            "old_state": {"state": "off"},
        },
    }


async def test_stream_update_skipped_when_no_handlers():
    events, ad = _make_events(handlers={})
    await events.process_event("default", _state_changed_event())
    ad.http.stream_update.assert_not_called()


async def test_stream_update_called_when_handler_present():
    events, ad = _make_events(handlers={"client-1": object()})
    await events.process_event("default", _state_changed_event())
    ad.state.set_state_simple.assert_called_once_with("default", "sensor.x", {"state": "on"})
    ad.http.stream_update.assert_called_once()


async def test_local_state_event_still_reaches_stream_without_rewriting_state():
    events, ad = _make_events(handlers={"client-1": object()})
    await events.process_event("default", _StateWrittenEvent(_state_changed_event()))
    ad.state.set_state_simple.assert_not_called()
    ad.http.stream_update.assert_awaited_once_with("default", _state_changed_event())


async def test_instrumentation_event_is_still_delivered_unchanged():
    events, ad = _make_events(handlers={"client-1": object()})
    await events.process_event("admin", _InstrumentationStateEvent(_state_changed_event()))
    ad.activity.record.assert_not_called()
    ad.state.set_state_simple.assert_not_called()
    ad.http.stream_update.assert_awaited_once_with("admin", _state_changed_event())


async def test_no_op_when_http_disabled():
    events, ad = _make_events(handlers={"client-1": object()})
    ad.http = None
    # Should not raise even though stream is unreachable.
    await events.process_event("default", _state_changed_event())


@pytest.mark.parametrize("stopping", [False, True])
@pytest.mark.parametrize("external", [False, True])
async def test_late_stream_updates_preserve_state_without_admitting_shutdown_work(stopping, external):
    events, ad = _make_events(handlers={"client-1": object()})
    producer = events.register_external_event("default", "example") if external else None
    ad.http.AD = ad
    ad.http.stream_update = partial(HTTP.stream_update, ad.http)
    ad.require_runtime_work = partial(AppDaemon.require_runtime_work, ad)
    ad.thread_async = ThreadAsync(ad)
    ad.stopping = stopping

    await events.process_event("default", _state_changed_event(), _external_producer=producer, _raise_errors=True)

    ad.state.set_state_simple.assert_called_once_with("default", "sensor.x", {"state": "on"})
    events.logger.error.assert_not_called()
    assert ad.thread_async.appq.empty() == stopping
    if not stopping:
        queued = ad.thread_async.appq.get_nowait()
        assert queued["function"] == ad.http.stream.process_event
        assert queued["args"] == (_state_changed_event() | {"namespace": "default"},) + ((producer,) if external else ())


@pytest.mark.parametrize("handlers", [{}, {"one": object()}, {"one": object(), "two": object()}])
async def test_state_event_count_is_independent_of_subscribers(handlers):
    events, ad = _make_events(handlers)
    await events.process_event("default", _state_changed_event())
    ad.activity.record.assert_called_once_with(STATE_EVENTS)


async def test_state_event_exclusions_and_headless_counting():
    events, ad = _make_events({})
    ad.http = None
    await events.process_event("default", _state_changed_event())
    ad.activity.record.assert_called_once_with(STATE_EVENTS)
    ad.activity.record.reset_mock()
    await events.process_event("admin", _state_changed_event())
    ad.activity.record.assert_called_once_with(STATE_EVENTS)
    ad.activity.record.reset_mock()
    await events.process_event("admin", _InstrumentationStateEvent(_state_changed_event()))
    unchanged = _state_changed_event()
    unchanged["data"]["old_state"] = unchanged["data"]["new_state"]
    await events.process_event("default", unchanged)
    missing_old = _state_changed_event()
    del missing_old["data"]["old_state"]
    await events.process_event("default", missing_old)
    removed = _state_changed_event()
    removed["data"]["new_state"] = None
    ad.state.remove_entity_simple = AsyncMock()
    await events.process_event("default", removed)
    await events.process_event("default", {"event_type": "state_changed", "data": {}})
    ad.activity.record.assert_not_called()


async def test_disabled_statistics_do_not_count_state_events():
    events, ad = _make_events({})
    ad.activity.active = False
    await events.process_event("default", _state_changed_event())
    ad.activity.record.assert_not_called()


@pytest.mark.parametrize("value", [1, datetime(2026, 12, 31, 16, 44, tzinfo=timezone.utc)])
async def test_classified_event_can_report_processing_failures(value, caplog):
    events, ad = _make_events({"client-1": object()})
    events.logger = logging.getLogger(__name__)
    producer = events.register_external_event("default", "example")
    error = RuntimeError("delivery failed")
    ad.http.stream_update.side_effect = error
    await producer.emit({"value": value})
    with pytest.raises(RuntimeError, match="delivery failed") as caught:
        await producer.emit({"value": value}, _raise_errors=True)
    assert caught.value is error
    assert "RuntimeError: delivery failed" in caplog.text
    if isinstance(value, datetime):
        assert value.isoformat() in caplog.text
