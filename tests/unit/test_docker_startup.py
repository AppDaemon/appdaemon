import os
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.ci, pytest.mark.unit]

ROOT = Path(__file__).resolve().parents[2]


def run_app_setup(conf: Path) -> None:
    script = (ROOT / "scripts/start.sh").read_text()
    setup, marker, _ = script.partition("# if dashboards folder")
    assert marker
    assert "CONF=/conf\n" in setup
    assert "CONF_SRC=/opt/conf\n" in setup
    setup = setup.replace("CONF=/conf\n", 'CONF="$TEST_CONF"\n', 1)
    setup = setup.replace("CONF_SRC=/opt/conf\n", 'CONF_SRC="$TEST_CONF_SRC"\n', 1)
    subprocess.run(
        ["sh", "-c", setup],
        env={**os.environ, "TEST_CONF": str(conf), "TEST_CONF_SRC": str(ROOT / "conf")},
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("existing_config", [None, "other.yaml", "nested/other.toml", "apps.yaml", "apps.toml"])
def test_existing_apps_directory_is_untouched(tmp_path: Path, existing_config: str | None) -> None:
    apps = tmp_path / "apps"
    apps.mkdir()
    if existing_config is not None:
        config = apps / existing_config
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("existing configuration")

    run_app_setup(tmp_path)

    assert {path.relative_to(apps) for path in apps.rglob("*") if path.is_file()} == ({Path(existing_config)} if existing_config else set())
    if existing_config is not None:
        assert config.read_text() == "existing configuration"


def test_new_apps_directory_gets_example_and_is_not_recreated(tmp_path: Path) -> None:
    run_app_setup(tmp_path)
    apps = tmp_path / "apps"
    assert (apps / "apps.yaml").read_text() == (ROOT / "conf/apps/apps.yaml.example").read_text()
    assert (apps / "hello.py").read_text() == (ROOT / "conf/apps/hello.py").read_text()

    (apps / "apps.yaml").unlink()
    (apps / "hello.py").unlink()
    run_app_setup(tmp_path)

    assert not (apps / "apps.yaml").exists()
    assert not (apps / "hello.py").exists()
