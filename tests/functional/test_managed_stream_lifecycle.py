import asyncio
import subprocess
import sys
import threading

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.storage import DatabaseOwnershipError
from appdaemon.stream.managed import ManagedADStream

from tests.conftest import ConfiguredAppDaemonFunc


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_housekeeping_runs_after_storage_initialization_and_stops(configured_appdaemon, tmp_path):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    config = {"config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml", "app_dir": app_dir}
    calls = []
    async with configured_appdaemon(extra_ad_cfg=config) as (ad, _):
        async def operation():
            calls.append(ad.storage._initialized)
            return 0

        ad.housekeeping.register("test", operation)
        await ad.initialize()
        assert calls == [True]
        assert ad.housekeeping._task is not None
        await ad.stop()
        assert ad.housekeeping._task is None


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_appdaemon_stop_closes_isolated_managed_connections(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    config = {"config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml", "app_dir": app_dir}
    async with configured_appdaemon(extra_ad_cfg=config) as (ad, _):
        await ad.initialize()
        await ad.auth.create_user("user", "User")
        _, credential = await ad.auth.create_access_token((await ad.auth.get_user("user"))["id"], "token", capabilities=set())
        app = web.Application()
        stream = ManagedADStream(ad, app, "ws")
        async with TestClient(TestServer(app)) as client, client.ws_connect("/stream") as socket:
            await socket.send_json(
                {
                    "request_type": "hello",
                    "request_id": "hello",
                    "data": {"client_name": "client", "token": credential},
                }
            )
            assert (await socket.receive_json(timeout=5))["response_success"]
            handler = next(iter(stream.handlers.values()))
            stopping = asyncio.create_task(ad.stop())
            assert (await socket.receive(timeout=10)).type == WSMsgType.CLOSE
            assert handler._invalidated and not stream.handlers
            await asyncio.wait_for(stopping, timeout=10)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_running_appdaemon_blocks_offline_writes_from_another_config(configured_appdaemon, tmp_path):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    config = {"config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml", "app_dir": app_dir}
    other = tmp_path / "other"
    other.mkdir()
    database = tmp_path / ".storage" / "appdaemon.db"
    (other / "appdaemon.yaml").write_text(
        f"appdaemon: {{}}\nauth:\n  mode: managed\nstorage:\n  url: sqlite+aiosqlite:///{database}\n",
        encoding="utf-8",
    )
    args = [sys.executable, "-m", "appdaemon.adctl", "auth", "bootstrap", "--offline", "--config-dir", str(other)]
    password = "first long password"

    async def bootstrap():
        return await asyncio.to_thread(subprocess.run, args, input=f"admin\n{password}\n{password}\n", capture_output=True, text=True, timeout=20)

    async with configured_appdaemon(extra_ad_cfg=config) as (ad, _):
        await ad.initialize()
        blocked = await bootstrap()
        assert blocked.returncode == 7, blocked.stderr
        assert "owned by another" in blocked.stderr
        await ad.stop()
        completed = await bootstrap()
        assert completed.returncode == 0, completed.stderr


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelled_startup_keeps_database_lock_until_migration_finishes(configured_appdaemon, tmp_path, monkeypatch):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    config = {"config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml", "app_dir": app_dir}
    started, release = threading.Event(), threading.Event()

    def blocked_migration():
        started.set()
        if not release.wait(timeout=10):
            raise TimeoutError("Migration test was not released")

    async with configured_appdaemon(extra_ad_cfg=config) as (ad, _):
        monkeypatch.setattr(ad.storage, "_run_migrations", blocked_migration)
        startup = asyncio.create_task(ad.initialize())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            startup.cancel()
            await asyncio.sleep(0)
            assert not startup.done()
            with pytest.raises(DatabaseOwnershipError):
                ad.storage.database_ownership().acquire()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await startup
        owner = ad.storage.database_ownership()
        owner.acquire()
        owner.release()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_offline_owner_blocks_appdaemon_startup(configured_appdaemon, tmp_path):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    config = {"config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml", "app_dir": app_dir}
    code = "import sys; from appdaemon.storage import Storage; lock = Storage(sys.argv[1]).database_ownership(); lock.acquire(); print('ready', flush=True); sys.stdin.read()"
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, str(tmp_path), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), 10) == b"ready\n"
        async with configured_appdaemon(extra_ad_cfg=config) as (ad, _):
            with pytest.raises(DatabaseOwnershipError):
                await ad.initialize()
            assert not ad.storage.database_path.exists()
            assert ad.shutdown_result.safe
        process.terminate()
        await asyncio.wait_for(process.wait(), 10)
        async with configured_appdaemon(extra_ad_cfg=config) as (replacement, _):
            assert replacement is not ad
            await replacement.initialize()
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), 10)
