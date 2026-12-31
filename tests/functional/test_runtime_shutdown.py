import asyncio
from unittest.mock import MagicMock

import pytest
from appdaemon.runtime import RuntimeShutdownError

pytestmark = [pytest.mark.functional, pytest.mark.ci]


@pytest.mark.asyncio
async def test_shared_retirement_survives_caller_cancellation(configured_appdaemon, monkeypatch):
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        log_info = MagicMock(wraps=ad._shutdown_logger.info)
        monkeypatch.setattr(ad._shutdown_logger, "info", log_info)
        entered, release = asyncio.Event(), asyncio.Event()
        original_stop = ad.plugins.stop

        async def stop_plugins():
            entered.set()
            await release.wait()
            await original_stop()

        monkeypatch.setattr(ad.plugins, "stop", stop_plugins)
        first = asyncio.create_task(ad.stop())
        second = asyncio.create_task(ad.stop())
        await asyncio.wait_for(entered.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert ad.shutdown_state == "stopping"
        assert not any(call.args[0] == "AppDaemon is stopped" for call in log_info.call_args_list)
        with pytest.raises(RuntimeShutdownError):
            ad.executor.submit(lambda: None)
        release.set()
        result = await asyncio.wait_for(second, 5)
        assert result.safe
        assert await ad.stop() is result
        assert sum(call.args[0] == "AppDaemon is stopped" for call in log_info.call_args_list) == 1
        with pytest.raises(RuntimeShutdownError):
            ad.start()


@pytest.mark.asyncio
async def test_owned_task_cannot_self_wait_on_retirement(configured_appdaemon):
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        with pytest.raises(RuntimeShutdownError, match="cannot await its own retirement"):
            await ad.create_task(ad.stop())
        assert not ad.stopping
