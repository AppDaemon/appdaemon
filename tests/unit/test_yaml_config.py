import builtins
import json
from pathlib import Path

import pytest
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file import yaml as yaml_file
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


@pytest.mark.parametrize("source", ["config", "config_unresolved", "secret", "include"])
def test_utf8_yaml_with_non_utf8_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    config_file = tmp_path / "apps.yaml"
    value = "\U0001f481"
    if source == "secret":
        (tmp_path / "secrets.yaml").write_bytes(f"name: '{value}'\n".encode())
        config = "apps: {name: !secret name}\n"
    elif source == "include":
        include_file = tmp_path / "included.yaml"
        include_file.write_bytes(f"name: '{value}'\n".encode())
        config = f"apps: !include {json.dumps(str(include_file))}\n"
    else:
        config = f"apps: {{name: '{value}'}}\n"
    config_file.write_bytes(config.encode("utf-8"))

    original_path_open = Path.open

    def path_open(path, mode="r", *args, **kwargs):
        kwargs.setdefault("encoding", "cp1252")
        return original_path_open(path, mode, *args, **kwargs)

    def include_open(file, mode="r", *args, **kwargs):
        kwargs.setdefault("encoding", "cp1252")
        return builtins.open(file, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(yaml_file, "open", include_open, raising=False)

    result = read_yaml_config(config_file, resolve_references=source != "config_unresolved")
    assert result == {"apps": {"name": value}}
