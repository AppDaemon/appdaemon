import asyncio
from unittest.mock import MagicMock

import appdaemon.__main__ as main_module
import appdaemon.appdaemon as runtime_module
import pytest
from appdaemon.__main__ import ADMain
from appdaemon.models.config.yaml import MainConfig
from appdaemon.runtime import RuntimeShutdownError
from appdaemon.supervisor import PreparedConfiguration, RuntimeSupervisor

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


@pytest.mark.asyncio
async def test_global_variable_locks_are_runtime_owned_and_thread_safe(configured_appdaemon):
    async with configured_appdaemon(app_cfgs={}) as (first, _):
        await first.utility.app_update_event.wait()
        assert (await first.stop()).safe
        async with configured_appdaemon(app_cfgs={}) as (second, _):
            await second.utility.app_update_event.wait()
            assert first.global_lock is not second.global_lock
            assert first.global_vars is not second.global_vars

            def update(ad):
                if not ad.global_lock.acquire(timeout=0.1):
                    return False
                try:
                    ad.global_vars["probe"] = True
                    return True
                finally:
                    ad.global_lock.release()

            with first.global_lock:
                assert not await asyncio.to_thread(update, first)
                assert await asyncio.to_thread(update, second)
                assert first.global_vars == {}
                assert second.global_vars == {"probe": True}
            assert await asyncio.to_thread(update, first)
            assert first.global_vars == {"probe": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["entrypoint", "supervisor"])
async def test_shutdown_duration_starts_at_runtime_retirement(configured_appdaemon, monkeypatch, path):
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        clock = MagicMock(return_value=100.0)
        monkeypatch.setattr(runtime_module, "perf_counter", clock, raising=False)
        monkeypatch.setattr(main_module, "perf_counter", lambda: 102.25)
        main = object.__new__(ADMain)
        main.AD = ad
        main.model = MainConfig(appdaemon=ad.config)
        main.logger = MagicMock()
        main.loop = MagicMock(spec=asyncio.AbstractEventLoop)
        main.loop.create_task.side_effect = ad.loop.create_task
        if path == "supervisor":
            configuration = PreparedConfiguration(main.model, {})

            async def initialize(_model):
                raise AssertionError("Shutdown must not initialize another runtime")

            main.supervisor = RuntimeSupervisor(
                configuration, lambda: configuration, initialize, lambda: ad,
                main.logger, loop=ad.loop,
            )
        with main.startup_text():
            if path == "entrypoint":
                main.stop()
                result = await ad.stop()
            else:
                result = await main.supervisor.request_stop()
            assert result.safe
            assert ad.stop_time == 100.0
            clock.return_value = 999.0
            assert await ad.stop() is result
            assert ad.stop_time == 100.0
            clock.assert_called_once_with()
        main.logger.info.assert_any_call(
            "AppDaemon main() stopped gracefully in %s",
            main_module.format_timedelta(2.25),
        )
