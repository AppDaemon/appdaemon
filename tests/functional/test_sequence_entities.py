from pathlib import Path

import pytest
import yaml
from appdaemon.dependency_manager import DependencyManager

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]

APP = """
from appdaemon.adapi import ADAPI


class Reader(ADAPI):
    def initialize(self):
        self.hall = self.get_state("sequence.hall", attribute="all", namespace="rules")
"""


async def test_sequence_entities_exist_before_apps_start(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path) -> None:
    (tmp_path / "sequence_reader.py").write_text(APP)
    config = {
        "sequence": {"hall": {"name": "Hall", "steps": [{"sleep": 1}]}},
        "reader": {"module": "sequence_reader", "class": "Reader"},
    }
    (tmp_path / "apps.yaml").write_text(yaml.safe_dump(config))

    async with configured_appdaemon(extra_ad_cfg={"app_dir": tmp_path}) as (ad, _):
        # The fixture clears the app config, so read it from the file like in a normal startup
        ad.app_management.dependency_manager = DependencyManager(python_files=[], config_files=[tmp_path / "apps.yaml"])
        await ad.utility.app_update_event.wait()

        hall = ad.app_management.get_app("reader").hall
        assert hall is not None
        assert hall["state"] == "idle"
        assert hall["attributes"]["friendly_name"] == "Hall"
        assert hall["attributes"]["loop"] is False
        assert len(hall["attributes"]["steps"]) == 1


async def test_startup_without_sequences(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path) -> None:
    async with configured_appdaemon(extra_ad_cfg={"app_dir": tmp_path}) as (ad, caplog):
        await ad.utility.app_update_event.wait()

        assert ad.state.list_namespace_entities("rules") == []
        assert not any(r.levelname == "ERROR" for r in caplog.records)
