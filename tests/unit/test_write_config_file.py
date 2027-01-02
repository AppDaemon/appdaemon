from pathlib import Path

import pytest
from appdaemon.utils.file import read_config_file, write_config_file

pytestmark = [pytest.mark.ci, pytest.mark.unit]


@pytest.mark.parametrize("extension", ["yaml", "toml"])
def test_failed_write_keeps_file(tmp_path: Path, extension: str) -> None:
    config = tmp_path / f"apps.{extension}"
    config.write_text("original")

    with pytest.raises(Exception):
        write_config_file(config, app={"module": "hello", "unsupported": object()})

    assert config.read_text() == "original"


@pytest.mark.parametrize("extension", ["yaml", "toml"])
def test_write_keeps_symlink_and_permissions(tmp_path: Path, extension: str) -> None:
    target = tmp_path / f"target.{extension}"
    target.touch()
    target.chmod(0o600)
    link = tmp_path / f"apps.{extension}"
    link.symlink_to(target)

    write_config_file(link, app={"module": "hello"})

    assert link.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o600
    assert read_config_file(target) == {"app": {"module": "hello"}}
