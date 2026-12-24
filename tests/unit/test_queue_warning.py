from queue import Queue
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.threads import Threading

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


@pytest.mark.asyncio
async def test_queue_warning_reads_thread_state():
    async def get_state(name, namespace, entity_id=None, attribute=None):
        return "2026-01-01T00:00:00+00:00" if attribute == "time_called" else "app.callback"

    queue = Queue()
    queue.put({})
    ad = MagicMock(qsize_warning_threshold=0, qsize_warning_iterations=1, qsize_warning_step=60)
    ad.state.get_state = get_state
    threading = Threading(ad)
    threading.threads = {"thread-0": {"queue": queue}}
    threading.dump_threads = AsyncMock()

    assert await threading.check_q_size(0, 1) == (1, 2)
    assert threading.logger.warning.call_args.args[1:] == ("thread-0", 1, "app.callback", "2026-01-01T00:00:00+00:00")


def test_resolve_thread_counts_can_suppress_summary():
    ad = MagicMock()
    ad.config.pin_threads = None
    ad.config.total_threads = None
    ad.config.pin_apps = True
    ad.app_management.pinned_app_count.return_value = 44
    app_config = ad.app_management.dependency_manager.app_deps.app_config
    app_config.active_app_count.return_value = 45

    threading = Threading(ad)

    assert threading.resolve_thread_counts(log_counts=False) == (45, 44)
    threading.logger.info.assert_not_called()

    assert threading.resolve_thread_counts(log_counts=True) == (45, 44)
    threading.logger.info.assert_called_once_with(
        "Starting %d total threads, %d threads for pinning",
        45,
        44,
    )
