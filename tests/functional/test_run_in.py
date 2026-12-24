import asyncio
import logging
import uuid

import pytest
from appdaemon.utils.parse import parse_timedelta
from appdaemon.utils.str import format_timedelta

from tests.conftest import ConfiguredAppDaemonFunc

logger = logging.getLogger("AppDaemon._test")

ERROR_MARGIN = 0.1  # Allow for event-loop and worker-thread scheduling jitter.


@pytest.mark.parametrize("delay", [None, 0, 0.5, "0.52", "00:0.3", "00:00:0.25", 1])
@pytest.mark.asyncio(loop_scope="session")
async def test_run_in_delay(configured_appdaemon: ConfiguredAppDaemonFunc, delay):
    delay_seconds = parse_timedelta(delay).total_seconds()
    register_delay = 0.1
    test_id = str(uuid.uuid4())

    app_cfgs = {
        "test_run_in": {
            "module": "scheduler_test_app",
            "class": "RunInTestApp",
            "delay": delay,
            "test_id": test_id,
            "register_delay": register_delay,
        }
    }

    async with configured_appdaemon(app_cfgs=app_cfgs, loggers=["test_run_in"]) as (_, caplog):
        async with asyncio.timeout(delay_seconds + register_delay + 5):
            while not any(
                record.name == "AppDaemon.test_run_in"
                and record.msg == "Run in callback executed with kwargs: %s"
                and isinstance(record.args, dict)
                and record.args.get("test_id") == test_id
                for record in caplog.records
            ):
                await asyncio.sleep(0.01)

        assert "RunInTestApp initialized" in caplog.text
        registered_ts = None
        for record in caplog.records:
            if record.name != "AppDaemon.test_run_in":
                continue
            match record:
                case logging.LogRecord(msg=str(msg), created=created_ts) if msg.startswith("Registering run_in"):
                    registered_ts = created_ts
                case logging.LogRecord(
                    msg="Run in callback executed with kwargs: %s",
                    args={"test_id": tid},
                    created=callback_ts,
                ) if tid == test_id:
                    assert registered_ts is not None, "Callback registration was not logged"
                    elapsed_time = callback_ts - registered_ts
                    error = elapsed_time - delay_seconds
                    logger.info(
                        "Scheduler run_in delay %s, elapsed time %s, error %s",
                        format_timedelta(delay), format_timedelta(elapsed_time), format_timedelta(error),
                    )
                    assert -0.01 <= error <= ERROR_MARGIN
                    break
        else:
            pytest.fail("Run in callback was not executed")
