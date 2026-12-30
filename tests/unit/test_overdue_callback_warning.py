from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.threads import Threading

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
    pytest.mark.asyncio,
]

BOOT = datetime(2026, 1, 1, tzinfo=UTC)
CALLBACK = "Blocker.block for blocker"


class OverdueHarness:
    """Drives a real Threading object with a fake clock. All times are in seconds since BOOT."""

    def __init__(self, threshold: float = 10, real_time: bool = True):
        self.now = 0.0
        self.states: dict[str, dict] = {}

        self.ad = MagicMock(thread_duration_warning_threshold=threshold, real_time=real_time, log_thread_actions=False, tz=UTC)
        self.ad.app_management.get_app_info.return_value = None
        self.ad.app_management.objects = {}
        self.ad.sched.get_now = AsyncMock(side_effect=lambda: BOOT + timedelta(seconds=self.now))
        self.ad.state.get_state = AsyncMock(side_effect=self._get_state)
        self.ad.state.set_state = AsyncMock(side_effect=self._set_state)
        self.ad.state.add_entity = AsyncMock(side_effect=self._add_entity)
        self.ad.state.add_to_state = AsyncMock()
        self.ad.state.add_to_attr = AsyncMock()

        self.threading = Threading(self.ad)
        self.threading.worker = lambda: None

    def _get_state(self, name, namespace, entity_id, attribute=None):
        match self.states.get(entity_id):
            case None:
                return 0
            case entity:
                return entity.get(attribute or "state")

    def _set_state(self, name, namespace, entity_id, **kwargs):
        self.states.setdefault(entity_id, {}).update(kwargs)

    def _add_entity(self, namespace, entity_id, state, attributes):
        self.states[entity_id] = {"state": state, **attributes}

    async def add_thread(self):
        await self.threading.add_thread(silent=True)
        self.set_alive(True)

    def set_alive(self, alive: bool):
        self.threading.get_thread = MagicMock(return_value=MagicMock(is_alive=MagicMock(return_value=alive)))

    async def start(self, at: float, callback: str = CALLBACK, thread_id: str = "thread-0"):
        self.now = at
        await self.threading.update_thread_info(thread_id, callback, "blocker", "scheduler", "uuid", False)

    async def finish(self, at: float, thread_id: str = "thread-0"):
        self.now = at
        await self.threading.update_thread_info(thread_id, "idle", "blocker", "scheduler", "uuid", False)

    async def check(self, *times: float) -> list[float]:
        """Runs the check at each of the times, and returns the times that logged a warning."""
        warned = []
        for self.now in times:
            before = self.threading.logger.warning.call_count
            await self.threading.check_overdue_and_dead_threads()
            warned.extend([self.now] * (self.threading.logger.warning.call_count - before))
        return warned


@pytest.fixture
def make_harness():
    async def _make(**kwargs) -> OverdueHarness:
        harness = OverdueHarness(**kwargs)
        await harness.add_thread()
        return harness

    return _make


def loop_times(start: float, end: float, period: float = 1.0013) -> list[float]:
    """Times of a utility loop, which never takes exactly 1 second"""
    return [start + i * period for i in range(int((end - start) / period) + 1)]


async def test_warns_once_per_interval(make_harness):
    harness = await make_harness()
    await harness.check(0.2)
    await harness.start(0.7)

    warned = await harness.check(*loop_times(1.3, 35))

    assert [int(t) for t in warned] == [10, 20, 30]


async def test_warning_names_callback_and_duration(make_harness):
    harness = await make_harness()
    await harness.start(0.7)

    await harness.check(10.648372)

    msg, *args = harness.threading.logger.warning.call_args.args
    assert msg % tuple(args) == "Excessive time spent in callback: Blocker.block for blocker - 10.6s"


async def test_no_warning_below_threshold(make_harness):
    harness = await make_harness()
    await harness.start(0)
    assert await harness.check(1.1, 5.2, 9.999) == []


async def test_warns_at_exactly_the_threshold(make_harness):
    harness = await make_harness()
    await harness.start(0)
    assert await harness.check(9, 10, 11, 20) == [10, 20]


async def test_slow_loop_does_not_skip_or_repeat(make_harness):
    """Several intervals passing between two checks is a single warning."""
    harness = await make_harness()
    await harness.start(0)
    assert await harness.check(5.1, 47.3, 48.3, 49.3, 50.3) == [47.3, 50.3]


async def test_threshold_shorter_than_loop(make_harness):
    harness = await make_harness(threshold=0.5)
    await harness.start(1.0)
    assert await harness.check(1.4, 2.4, 3.4) == [2.4, 3.4]


@pytest.mark.parametrize("callback", [CALLBACK, "Blocker.other for blocker"], ids=["same", "different"])
async def test_next_callback_starts_over(make_harness, callback: str):
    harness = await make_harness()
    await harness.start(0)
    assert await harness.check(9.1, 10.1, 24.1) == [10.1, 24.1]

    await harness.finish(25.5)
    await harness.start(26.5, callback)

    assert await harness.check(27.1, 35.1, 36.1, 37.1, 46.1) == [36.1, 46.1]


async def test_no_warning_when_idle(make_harness):
    harness = await make_harness()
    assert await harness.check(5.1, 30.1) == []  # time_called is "never"
    await harness.start(31)
    await harness.finish(32)
    assert await harness.check(45.1, 60.1) == []


async def test_threads_are_independent(make_harness):
    harness = await make_harness()
    await harness.add_thread()
    await harness.start(0, "first")
    await harness.start(5, "second", thread_id="thread-1")

    assert await harness.check(10.1, 15.1, 16.1) == [10.1, 15.1]

    assert [call.args[1] for call in harness.threading.logger.warning.call_args_list] == ["first", "second"]


async def test_restarted_thread_starts_over(make_harness):
    harness = await make_harness()
    await harness.start(0)
    assert await harness.check(10.1) == [10.1]

    harness.set_alive(False)
    assert await harness.check(20.1) == []
    harness.set_alive(True)
    await harness.start(25)

    assert await harness.check(30.1, 35.1) == [35.1]


@pytest.mark.parametrize("kwargs", [{"threshold": 0}, {"real_time": False}], ids=["disabled", "time_travel"])
async def test_not_checked(make_harness, kwargs):
    harness = await make_harness(**kwargs)
    await harness.start(0)
    assert await harness.check(10.1, 20.1) == []


@pytest.mark.parametrize("threshold, count", [(0, 0), (10, 1)], ids=["disabled", "default"])
async def test_completed_callback_warning(make_harness, threshold: float, count: int):
    harness = await make_harness(threshold=threshold)
    await harness.start(0)
    await harness.finish(12)
    assert harness.threading.logger.warning.call_count == count


@pytest.mark.parametrize("threshold, count", [(0, 0), (10, 1)], ids=["disabled", "default"])
async def test_busy_token_prevents_duplicate_completion_warning_and_decrement(make_harness, threshold: float, count: int):
    harness = await make_harness(threshold=threshold)
    token = [False]
    await harness.threading.update_thread_info("thread-0", CALLBACK, "blocker", "scheduler", "uuid", False, _busy_token=token)
    assert token == [True]

    harness.now = 12
    for _ in range(2):
        await harness.threading.update_thread_info("thread-0", "idle", "blocker", "scheduler", "uuid", False, _busy_token=token)

    assert token == [False]
    assert harness.threading.logger.warning.call_count == count
    decrements = [
        call for call in harness.ad.state.add_to_state.call_args_list
        if call.args[-2:] == ("sensor.threads_current_busy", -1)
    ]
    assert len(decrements) == 1
