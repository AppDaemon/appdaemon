from pathlib import Path

from appdaemon.utils.file import read_config_file
from appdaemon.utils.file.yaml import read_yaml_config


def test_comment_only_yaml_is_empty_config(tmp_path: Path) -> None:
    config_file = tmp_path / "commented_app.yaml"
    config_file.write_text(
        "#test:\n"
        "#    module: test\n"
        "#    class: Test\n"
        "#    ar: !secret autoremote_url_start\n"
        "#    grocy_api_key: !secret grocy_api_key\n"
    )

    assert read_yaml_config(config_file) == {}
    assert read_config_file(config_file, app_config=True) == {}
