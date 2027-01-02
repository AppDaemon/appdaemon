import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from appdaemon.appdaemon import AppDaemon
from appdaemon.models.config.app import AllAppConfig

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


def write_sequences(file: Path, *names: str, sleep: float = 0.01, **other_config) -> None:
    sequences = {name: {"name": f"{name} from {file.stem}", "steps": [{"sleep": sleep}]} for name in names}
    file.write_text(yaml.safe_dump({"sequence": sequences, **other_config} if sequences else other_config))


class SequenceFiles:
    """Changes config files while AppDaemon is running"""

    def __init__(self, ad: AppDaemon, app_dir: Path):
        self.ad = ad
        self.app_dir = app_dir

    @asynccontextmanager
    async def change(self) -> AsyncGenerator[None]:
        """Makes AppDaemon see all of the changes made in the context at the same time"""
        async with self.ad.app_management.check_updates_lock:
            yield
        await self.ad.app_management.check_app_updates()

    @property
    def loaded(self) -> dict[str, str]:
        """Maps the name of each loaded sequence to the name of the file it came from"""
        return {name: seq.config_path.stem for name, seq in self.ad.sequences.config.root.items()}

    @property
    def entities(self) -> set[str]:
        return {entity for entity in self.ad.state.state["rules"] if entity.startswith("sequence.")}


@pytest.fixture
def start(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path):
    """Starts AppDaemon with the sequences that are already in the app directory"""

    @asynccontextmanager
    async def _start() -> AsyncGenerator[SequenceFiles]:
        async with configured_appdaemon(extra_ad_cfg={"app_dir": tmp_path}) as (ad, _):
            await ad.utility.app_update_event.wait()
            async with ad.app_management.check_updates_lock:
                # The fixture starts without reading the files
                ad.app_management.dependency_manager.app_deps.app_config = AllAppConfig.from_config_files(tmp_path.glob("*.yaml"))
            yield SequenceFiles(ad, tmp_path)

    return _start


async def test_add_file(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "hall.yaml", "hall")
    async with start() as files:
        async with files.change():
            write_sequences(tmp_path / "porch.yaml", "porch")
        assert files.loaded == {"hall": "hall", "porch": "porch"}
        assert files.entities >= {"sequence.porch"}
        assert await files.ad.sequences.run_sequence("test", "default", "hall") is not None


async def test_edit_one_file(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "hall.yaml", "hall", "stairs")
    write_sequences(tmp_path / "porch.yaml", "porch")
    async with start() as files:
        async with files.change():
            write_sequences(tmp_path / "hall.yaml", "hall", "attic", sleep=0.02)
        assert files.loaded == {"hall": "hall", "attic": "hall", "porch": "porch"}
        assert files.ad.sequences.config.root["hall"].steps[0].sleep.total_seconds() == 0.02


async def test_delete_files(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "hall.yaml", "hall")
    write_sequences(tmp_path / "porch.yaml", "porch")
    async with start() as files:
        async with files.change():
            (tmp_path / "hall.yaml").unlink()
        assert files.loaded == {"porch": "porch"}
        assert files.entities == {"sequence.porch"}

        async with files.change():
            (tmp_path / "porch.yaml").unlink()
        assert files.loaded == {}
        assert files.entities == set()


async def test_remove_sequence_key(start, tmp_path: Path) -> None:
    app = {"module": "missing", "class": "Missing", "disable": True}
    write_sequences(tmp_path / "hall.yaml", "hall", app=app)
    write_sequences(tmp_path / "porch.yaml", "porch")
    async with start() as files:
        async with files.change():
            write_sequences(tmp_path / "hall.yaml", app=app)
        assert files.loaded == {"porch": "porch"}
        assert "app" in files.ad.app_management.app_config.root


async def test_move_sequence(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "hall.yaml", "hall", "stairs")
    write_sequences(tmp_path / "porch.yaml", "porch")
    async with start() as files:
        async with files.change():
            write_sequences(tmp_path / "hall.yaml", "hall")
            write_sequences(tmp_path / "porch.yaml", "porch", "stairs")
        assert files.loaded == {"hall": "hall", "porch": "porch", "stairs": "porch"}
        assert "sequence.stairs" in files.entities


async def test_same_name_in_two_files(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "first.yaml", "hall")
    async with start() as files:
        async with files.change():
            write_sequences(tmp_path / "second.yaml", "hall")
        assert files.loaded == {"hall": "second"}

        # The other file still defines it
        async with files.change():
            (tmp_path / "second.yaml").unlink()
        assert files.loaded == {"hall": "first"}

        async with files.change():
            (tmp_path / "first.yaml").unlink()
        assert files.loaded == {}
        assert files.entities == set()


async def test_delete_running_sequence(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "hall.yaml", "hall", sleep=60)
    async with start() as files:
        task = await files.ad.sequences.run_sequence("test", "default", "hall")
        while await files.ad.sequences.get_state("hall") != "active":
            await asyncio.sleep(0.01)

        async with files.change():
            (tmp_path / "hall.yaml").unlink()
        await asyncio.wait([task], timeout=5)
        assert task.done()
        assert files.entities == set()


async def test_running_sequence_is_unaffected(start, tmp_path: Path) -> None:
    write_sequences(tmp_path / "hall.yaml", "hall", sleep=60)
    async with start() as files:
        task = await files.ad.sequences.run_sequence("test", "default", "hall")
        while await files.ad.sequences.get_state("hall") != "active":
            await asyncio.sleep(0.01)

        async with files.change():
            write_sequences(tmp_path / "porch.yaml", "porch")
        assert not task.done()
        assert await files.ad.sequences.get_state("hall") == "active"
        assert await files.ad.sequences.get_state("porch") == "idle"


INVALID_APP = {"module": "no_class"}


@pytest.mark.parametrize("error", ["syntax", "invalid app"])
async def test_break_and_repair_file(start, tmp_path: Path, caplog: pytest.LogCaptureFixture, error: str) -> None:
    hall = tmp_path / "hall.yaml"
    write_sequences(hall, "hall", sleep=60)
    write_sequences(tmp_path / "porch.yaml", "porch")
    async with start() as files:
        task = await files.ad.sequences.run_sequence("test", "default", "hall")
        while await files.ad.sequences.get_state("hall") != "active":
            await asyncio.sleep(0.01)

        async with files.change():
            if error == "syntax":
                hall.write_text("sequence: [")
            else:
                write_sequences(hall, "hall", sleep=60, app=INVALID_APP)
        assert "BadAppConfigFile" in caplog.text
        assert files.loaded == {"hall": "hall", "porch": "porch"}
        assert not task.done()
        assert await files.ad.sequences.get_state("hall") == "active"

        async with files.change():
            write_sequences(hall, "hall", sleep=60)
        assert files.loaded == {"hall": "hall", "porch": "porch"}
        assert not task.done()
        assert await files.ad.sequences.get_state("hall") == "active"
        assert "sequence config" not in caplog.text.lower()


async def test_repair_file_without_sequence(start, tmp_path: Path) -> None:
    hall = tmp_path / "hall.yaml"
    write_sequences(hall, "hall", "stairs")
    async with start() as files:
        async with files.change():
            hall.write_text("sequence: [")
        assert set(files.loaded) == {"hall", "stairs"}

        async with files.change():
            write_sequences(hall, "hall")
        assert files.loaded == {"hall": "hall"}
        assert files.entities == {"sequence.hall"}


async def test_delete_broken_file(start, tmp_path: Path) -> None:
    hall = tmp_path / "hall.yaml"
    write_sequences(hall, "hall")
    async with start() as files:
        async with files.change():
            hall.write_text("sequence: [")
        assert files.loaded == {"hall": "hall"}

        async with files.change():
            hall.unlink()
        assert files.loaded == {}
        assert files.entities == set()


async def test_remove_sequence_ignores_errors_in_other_files(start, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    app = {"module": "missing", "class": "Missing", "disable": True}
    write_sequences(tmp_path / "first.yaml", "hall", app=app, invalid=INVALID_APP)
    write_sequences(tmp_path / "other.yaml", "porch", app=app)
    (tmp_path / "broken.yaml").write_text("sequence: [")
    async with start() as files:
        async with files.change():
            write_sequences(tmp_path / "second.yaml", "hall", "stairs")
        assert files.loaded["hall"] == "second"

        caplog.clear()
        async with files.change():
            (tmp_path / "second.yaml").unlink()
        assert not [r.getMessage() for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
        assert files.loaded == {"hall": "first", "porch": "other"}
        assert files.entities == {"sequence.hall", "sequence.porch"}


async def test_rename_file_while_sequence_runs(start, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    hall = tmp_path / "hall.yaml"
    write_sequences(hall, "hall", sleep=60)
    async with start() as files:
        task = await files.ad.sequences.run_sequence("test", "default", "hall")
        while await files.ad.sequences.get_state("hall") != "active":
            await asyncio.sleep(0.01)

        async with files.change():
            hall.rename(tmp_path / "renamed.yaml")
        assert files.loaded == {"hall": "renamed"}
        assert not task.done()
        assert await files.ad.sequences.get_state("hall") == "active"
        assert "sequence config" not in caplog.text.lower()


async def test_empty_sequence_key(start, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    hall = tmp_path / "hall.yaml"
    write_sequences(hall, "hall")
    async with start() as files:
        async with files.change():
            hall.write_text("sequence:\n#  hall:\n#    steps: []\n")
        assert files.loaded == {}
        assert files.entities == set()
        assert "BadAppConfigFile" not in caplog.text


@pytest.mark.parametrize("hot_reload", [True, False])
async def test_hot_reload(start, tmp_path: Path, hot_reload: bool) -> None:
    def write(sleep: int) -> None:
        hall = {"steps": [{"sleep": sleep}], "hot_reload": hot_reload}
        (tmp_path / "hall.yaml").write_text(yaml.safe_dump({"sequence": {"hall": hall}}))

    write(60)
    (tmp_path / "hot_reload_app.py").write_text("from appdaemon.adapi import ADAPI\n\n\nclass HotReload(ADAPI):\n    def initialize(self):\n        pass\n")
    (tmp_path / "hot_reload_app.yaml").write_text("hot_reload_app:\n  module: hot_reload_app\n  class: HotReload\n")
    async with start() as files:
        async with files.change():
            pass
        app = files.ad.app_management.objects["hot_reload_app"]
        await files.ad.sequences.run_sequence("hot_reload_app", "default", "hall")
        async with files.change():
            write(30)
        assert (files.ad.app_management.objects["hot_reload_app"] is not app) == hot_reload
