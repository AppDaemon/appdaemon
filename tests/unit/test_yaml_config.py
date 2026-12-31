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
        if "b" not in mode:
            kwargs.setdefault("encoding", "cp1252")
        return original_path_open(path, mode, *args, **kwargs)

    def include_open(file, mode="r", *args, **kwargs):
        kwargs.setdefault("encoding", "cp1252")
        return builtins.open(file, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(yaml_file, "open", include_open, raising=False)

    result = read_yaml_config(config_file, resolve_references=source != "config_unresolved")
    assert result == {"apps": {"name": value}}


def test_secret_resolution_is_local_to_each_yaml_read(tmp_path):
    first = tmp_path / "first"
    first.mkdir()
    (first / "secrets.yaml").write_text("value: private-fixture\n")
    (first / "config.yaml").write_text("app: {value: !secret value}\n")
    assert read_config_file(first / "config.yaml") == {"app": {"value": "private-fixture"}}
    second = tmp_path / "second.yaml"
    second.write_text("app: {value: !secret value}\n")
    from appdaemon.exceptions import ConfigReadFailure

    with pytest.raises(ConfigReadFailure):
        read_config_file(second)


def test_config_snapshot_reuses_consumed_include_and_secret_bytes(tmp_path):
    from appdaemon.utils.file.snapshot import capture_sources, sources_changed

    included = tmp_path / "included.yaml"
    included.write_text("value: !secret value\n")
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text("value: original\n")
    main = tmp_path / "main.yaml"
    main.write_text(f"app: !include {json.dumps(str(included))}\n")
    with capture_sources() as sources:
        assert read_config_file(main) == {"app": {"value": "original"}}
        secrets.write_text("value: changed\n")
        included.write_text("value: different\n")
        assert read_config_file(main) == {"app": {"value": "original"}}
    assert set(sources) == {main, included, secrets}
    assert sources_changed(sources)
    assert read_config_file(main) == {"app": {"value": "different"}}


@pytest.mark.parametrize("reference", ["!secret absent", "!env REL13B_ABSENT_ENV"])
def test_unresolved_toml_reference_rejects_preflight(tmp_path, monkeypatch, reference):
    from appdaemon.exceptions import ConfigReadFailure

    monkeypatch.delenv("REL13B_ABSENT_ENV", raising=False)
    main = tmp_path / "appdaemon.toml"
    main.write_text(f'[appdaemon]\nvalue = "{reference}"\n')
    with pytest.raises(ConfigReadFailure):
        read_config_file(main)


def test_toml_snapshot_preserves_resolved_secrets_and_environment(tmp_path, monkeypatch):
    from appdaemon.utils.file.snapshot import capture_sources, sources_changed

    monkeypatch.setenv("REL13B_ENV", "environment-fixture")
    main = tmp_path / "appdaemon.toml"
    main.write_text('[appdaemon]\nsecret = "!secret value"\nenvironment = "!env REL13B_ENV"\n')
    secrets = tmp_path / "secrets.toml"
    secrets.write_text('value = "original"\n')
    with capture_sources() as sources:
        assert read_config_file(main) == {"appdaemon": {"secret": "original", "environment": "environment-fixture"}}
    secrets.write_text('value = "changed"\n')
    assert sources_changed(sources)
