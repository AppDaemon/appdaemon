import asyncio
import sys
import threading

import pytest

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning"),
]


@pytest.mark.parametrize(
    "extra_ad_cfg",
    [{}, {"thread_duration_warning_threshold": 0}, {"timewarp": 2}],
    ids=["default", "no_threshold", "time_travel"],
)
async def test_dead_thread_is_restarted(configured_appdaemon: ConfiguredAppDaemonFunc, extra_ad_cfg: dict) -> None:
    """An app calling sys.exit() kills its worker thread. The new one has to run the callbacks that were waiting."""
    app_name = "hello_world"
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    threads: list[threading.Thread] = []

    def exits(**kwargs):
        threads.append(threading.current_thread())
        started.set()
        release.wait(10)
        sys.exit()

    def waiting(**kwargs):
        threads.append(threading.current_thread())
        finished.set()

    app_cfgs = {app_name: {"module": "hello", "class": "HelloWorld"}}
    extra_ad_cfg = {"production_mode": True, **extra_ad_cfg}  # Don't reload the app if another test touches its file
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg=extra_ad_cfg) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        app = ad.app_management.objects[app_name].object
        queue = ad.threading.get_q("thread-0")

        await app.run_in(exits, 0)
        assert await asyncio.to_thread(started.wait, 5)
        await app.run_in(waiting, 0)
        async with asyncio.timeout(5):
            while queue.empty():
                await asyncio.sleep(0.05)
        release.set()

        assert await asyncio.to_thread(finished.wait, 5), "The waiting callback never ran"
        await asyncio.to_thread(queue.join)

        old, new = threads
        assert old is not new
        assert old.name == new.name == "thread-0"
        assert ad.threading.get_thread("thread-0") is new
        assert ad.threading.get_q("thread-0") is queue

        # Later checks have nothing to report
        assert "Thread thread-0 has died" in caplog.text
        caplog.clear()
        await ad.threading.check_overdue_and_dead_threads()
        assert new.is_alive()
        assert "has died" not in caplog.text
        assert await ad.threading.get_state("thread.thread-0") == "idle"
        assert await ad.threading.get_state(f"app.{app_name}") == "idle"
