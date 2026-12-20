import logging
from unittest.mock import AsyncMock

import pytest

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


async def test_scheduler_failure_is_logged_at_error(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_name = "exception_level_app"
    async with configured_appdaemon(
        app_cfgs={app_name: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        app = ad.app_management.objects[app_name].object
        handle = await app.run_in(lambda **kwargs: None, 60)
        entry = ad.sched.schedule[app_name][handle]
        monkeypatch.setattr(ad.threading, "dispatch_worker", AsyncMock(side_effect=RuntimeError("dispatch failed")))
        caplog.clear()

        await ad.sched.exec_schedule(app_name, entry, handle)

        records = [r for r in caplog.records if r.name == f"Error.{app_name}"]
        assert any("RuntimeError: dispatch failed" in r.getMessage() for r in records)
        assert {r.levelno for r in records} == {logging.ERROR}
