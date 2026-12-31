import builtins
import json
import logging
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


def test_duplicate_keys_are_logged_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config_file = tmp_path / "apps.yaml"
    config_file.write_text(
        "my_app:\n"
        "  module: first\n"
        "other_app:\n"
        "  module: other\n"
        "  level: 1\n"
        "  level: 2\n"
        "my_app:\n"
        "  module: second\n"
    )  # fmt: skip

    with caplog.at_level(logging.WARNING, logger=yaml_file.logger.name):
        config = read_yaml_config(config_file)

    # The last value still wins, as before
    assert config == {"my_app": {"module": "second"}, "other_app": {"module": "other", "level": 2}}
    assert caplog.messages == [
        f"Duplicate key 'level' in {config_file}: line 6 replaces line 5",
        f"Duplicate key 'my_app' in {config_file}: line 7 replaces line 1",
    ]


def test_duplicate_keys_in_included_file_are_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    include_file = tmp_path / "included.yaml"
    include_file.write_text("name: first\nname: second\n")
    config_file = tmp_path / "apps.yaml"
    config_file.write_text(f"apps: !include {json.dumps(str(include_file))}\n")

    with caplog.at_level(logging.WARNING, logger=yaml_file.logger.name):
        assert read_yaml_config(config_file) == {"apps": {"name": "second"}}

    assert caplog.messages == [f"Duplicate key 'name' in {include_file}: line 2 replaces line 1"]


@pytest.mark.parametrize(
    "config",
    [
        pytest.param("a: {name: x}\nb: {name: y}\n", id="same_key_in_siblings"),
        pytest.param("1: x\n'1': y\n", id="different_types"),
        pytest.param("base: &base {level: 1}\napp:\n  <<: *base\n  level: 2\n", id="merge_override"),
        pytest.param("a: &a {x: 1}\nb: &b {y: 1}\napp:\n  <<: *a\n  <<: *b\n", id="two_merges"),
        pytest.param(
            "base: &base {level: 1}\nx: {deep: &deep {<<: *base, level: 2}}\napp: {<<: *deep, level: 3}\n",
            id="nested_merge_override",
        ),
    ],
)
def test_valid_repeated_keys_are_not_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture, config: str) -> None:
    config_file = tmp_path / "apps.yaml"
    config_file.write_text(config)

    with caplog.at_level(logging.WARNING, logger=yaml_file.logger.name):
        assert read_yaml_config(config_file)

    assert caplog.messages == []
