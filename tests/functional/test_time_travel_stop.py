from time import perf_counter

import pytest

from tests.conftest import ConfiguredAppDaemonFunc


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("timewarp", [2, 0])
async def test_time_travel_stops_quickly(configured_appdaemon: ConfiguredAppDaemonFunc, timewarp: int) -> None:
    """Events that are waiting to kick the scheduler must not hold up the shutdown."""
    app_cfgs = {"hello_world": {"module": "hello", "class": "HelloWorld"}}
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg={"timewarp": timewarp}) as (ad, _):
        await ad.utility.app_update_event.wait()
        start = perf_counter()

    assert perf_counter() - start < 1
