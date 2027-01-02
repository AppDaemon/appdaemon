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
