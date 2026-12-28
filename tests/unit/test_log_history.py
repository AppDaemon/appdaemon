import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from appdaemon.log_history import LogHistory

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def record(message):
    return logging.LogRecord("example.worker", logging.WARNING, __file__, 1, message, (), None)


@pytest.mark.asyncio
async def test_snapshot_boundary_and_bounded_catchup():
    history = LogHistory(max_records=3, max_bytes=1024 * 1024)
    history.append("main_log", record("first"))
    subscription, snapshot = history.subscribe()
    history.append("main_log", record("second\ntraceback"))
    update = await asyncio.wait_for(subscription.get(snapshot["epoch"], snapshot["sequence"]), 1)
    assert [item["message"] for item in update["records"]] == ["second\ntraceback"]
    assert update["records"][0]["logger"] == "example.worker"
    assert not update["gap"]
    history.unsubscribe(subscription)
    for i in range(10):
        history.append("custom", record(str(i)))
    subscription, resumed = history.subscribe(snapshot["epoch"], snapshot["sequence"])
    assert resumed["gap"]
    assert len(resumed["records"]) == 3
    assert resumed["evicted"] == 9
    history.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_concurrent_burst_and_record_limits():
    history = LogHistory(max_records=1000, max_bytes=32 * 1024)
    subscription, snapshot = history.subscribe()
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda i: history.append("main", record(f"{i}:" + "x" * 50000)), range(80)))
    update = await asyncio.wait_for(subscription.get(snapshot["epoch"], 0), 1)
    assert update["gap"]
    assert update["records"]
    assert all(item["truncated"] for item in update["records"])
    assert [item["sequence"] for item in update["records"]] == sorted(item["sequence"] for item in update["records"])
    assert history._bytes <= history.max_bytes
    history.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_concurrent_snapshot_and_delivery_have_no_duplicates_or_gaps():
    history = LogHistory(max_records=2000, max_bytes=8 * 1024 * 1024)
    start = threading.Event()

    def produce():
        start.wait()
        for i in range(1000):
            history.append("main", record(str(i)))

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(produce)
        start.set()
        subscription, snapshot = history.subscribe()
        future.result()
    records = list(snapshot["records"])
    if snapshot["sequence"] < 1000:
        update = await asyncio.wait_for(subscription.get(snapshot["epoch"], snapshot["sequence"]), 1)
        assert not update["gap"]
        records.extend(update["records"])
    assert [item["sequence"] for item in records] == list(range(1, 1001))
    history.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_restart_is_reported_as_gap():
    history = LogHistory()
    subscription, snapshot = history.subscribe("old-epoch", 0)
    assert snapshot["gap"]
    history.unsubscribe(subscription)


@pytest.mark.asyncio
async def test_capture_failure_reports_gap_and_exception_content():
    history = LogHistory()
    subscription, snapshot = history.subscribe()
    try:
        raise ValueError("multiline\nfailure")
    except ValueError:
        import sys

        failure = logging.LogRecord("example", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
        history.append("error", failure)
    history.failed()
    update = await asyncio.wait_for(subscription.get(snapshot["epoch"], 0), 1)
    assert update["gap"]
    assert "ValueError: multiline" in update["records"][0]["exception"]
    assert update["sequence"] == 2
    history.unsubscribe(subscription)
