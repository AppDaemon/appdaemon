import asyncio
import logging
import uuid

import pytest
from appdaemon.utils.parse import parse_timedelta
from appdaemon.utils.str import format_timedelta

from tests.conftest import ConfiguredAppDaemonFunc

logger = logging.getLogger("AppDaemon._test")

TOLERANCE = 0.2
"""Allowed lateness in seconds, with room for a busy machine"""


@pytest.mark.parametrize("delay", [None, 0, 0.5, "0.52", "00:0.3", "00:00:0.25", 1])
@pytest.mark.asyncio(loop_scope="session")
async def test_run_in_delay(configured_appdaemon: ConfiguredAppDaemonFunc, delay):
    run_time = parse_timedelta(delay).total_seconds()
    run_time += 0.5  # Leave time for a late callback to be logged
    register_delay = 0.1
    run_time += register_delay
    test_id = str(uuid.uuid4())  # Generate a unique test ID for each run

    app_cfgs = {
        "test_run_in": {
            "module": "scheduler_test_app",
            "class": "RunInTestApp",
        }
    }

    kwargs = dict(delay=delay, test_id=test_id, register_delay=register_delay)

    async with configured_appdaemon(app_cfgs=app_cfgs, loggers=['test_run_in']) as (ad, caplog):
        async with ad.app_management.app_run_context("test_run_in", **kwargs):
            logger.info(f"===== Running app test_run_in for {format_timedelta(run_time)}")
            if run_time is not None:
                await asyncio.sleep(run_time)

            assert "RunInTestApp initialized" in caplog.text
            registered = executed = None
            for record in caplog.records:
                match record:
                    case logging.LogRecord(msg=str(msg), created=created) if msg.startswith("Registering run_in"):
                        # The app registers two callbacks, and the last one before the callback runs is the one to time
                        registered = created
                    case logging.LogRecord(
                        msg="Run in callback executed with kwargs: %s",
                        args={"test_id": tid},
                        created=created,
                    ) if tid == test_id:
                        executed = created
                        break

            assert registered is not None, "Run in callback was not registered"
            assert executed is not None, "Run in callback was not executed"
            error = executed - registered - parse_timedelta(delay).total_seconds()
            logger.info(f"Scheduler run_in finished with delay {format_timedelta(delay)}, error {format_timedelta(error)}")
            assert error >= 0, "Callback ran early"
            assert error <= TOLERANCE, "Callback ran late"
