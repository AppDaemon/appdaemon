from pathlib import Path

import pytest
import yaml

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


async def test_add_first_sequence_while_running(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path) -> None:
    async with configured_appdaemon(extra_ad_cfg={"app_dir": tmp_path}) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        async with ad.app_management.check_updates_lock:
            config = {"sequence": {"hall": {"name": "Hall", "steps": [{"sleep": 0.01}]}}}
            (tmp_path / "sequences.yaml").write_text(yaml.safe_dump(config))
        await ad.app_management.check_app_updates()

        assert await ad.sequences.get_state("hall") == "idle"
        task = await ad.sequences.run_sequence("test", "default", "hall")
        await task
        assert await ad.sequences.get_state("hall") == "idle"
        assert not any(r.levelname == "ERROR" for r in caplog.records)


async def test_run_unknown_sequence_without_any_configured(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path) -> None:
    async with configured_appdaemon(extra_ad_cfg={"app_dir": tmp_path}) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        assert await ad.sequences.run_sequence("test", "default", "hall") is None
        assert 'Unknown sequence "hall"' in caplog.text
