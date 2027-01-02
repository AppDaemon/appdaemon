import asyncio
from unittest.mock import MagicMock

import pytest
from appdaemon.scheduler import Scheduler
from appdaemon.utility_loop import Utility

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
    pytest.mark.asyncio,
]


@pytest.fixture
def sched() -> Scheduler:
    ad = MagicMock(stopping=False, stop_event=asyncio.Event())
    ad.utility = Utility(ad)
    sched = Scheduler.__new__(Scheduler)
    sched.AD = ad
    sched.sleep_task = None
    return sched


async def test_kick_ends_sleep(sched: Scheduler):
    sleep = asyncio.create_task(sched.sleep(60))
    await asyncio.sleep(0)

    await asyncio.wait_for(sched.kick(), 0.5)

    assert await asyncio.wait_for(sleep, 0.5) is True


async def test_kick_waits_for_next_sleep(sched: Scheduler):
    """A kick while the scheduler is busy, or hasn't started, interrupts its next sleep."""
    kick = asyncio.create_task(sched.kick())
    await asyncio.sleep(0.1)
    assert not kick.done()

    assert await asyncio.wait_for(sched.sleep(60), 2) is True
    await asyncio.wait_for(kick, 0.5)


async def test_waiting_kick_ends_when_stopping(sched: Scheduler):
    kick = asyncio.create_task(sched.kick())
    await asyncio.sleep(0.1)

    sched.AD.stopping = True
    sched.AD.stop_event.set()

    await asyncio.wait_for(kick, 0.5)


async def test_kick_after_stop_returns(sched: Scheduler):
    sched.AD.stopping = True
    sched.AD.stop_event.set()
    await asyncio.wait_for(sched.kick(), 0.5)


async def test_kick_returns_when_the_scheduler_never_sleeps(sched: Scheduler):
    sched.AD.timewarp = 0

    await asyncio.wait_for(sched.kick(), 0.5)
