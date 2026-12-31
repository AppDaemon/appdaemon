import builtins
import json
import traceback
from pathlib import Path

import pytest
from appdaemon.exceptions import ConfigReadFailure
from appdaemon.models.config.yaml import MainConfig
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file import yaml as yaml_file
from appdaemon.utils.file.yaml import read_yaml_config, yaml_secret_context

pytestmark = [pytest.mark.unit, pytest.mark.ci]


@pytest.fixture
def inherited_yaml(tmp_path):
    main = tmp_path / "appdaemon.yaml"
    main.write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\n")
    (tmp_path / "secrets.yaml").write_text("shared: synthetic-main-secret\nmain_only: synthetic-main-only\n")
    nested = tmp_path / "apps/nested"
    nested.mkdir(parents=True)
    app = nested / "apps.yaml"
    app.write_text("app: {module: fixture, class: Fixture, credential: !secret shared}\n")
    return main, app


@pytest.mark.parametrize("selection", ["main", "main_explicit", "local", "explicit", "missing_explicit"])
def test_nested_yaml_inherits_main_secrets_with_existing_file_precedence(inherited_yaml, selection):
    main, app = inherited_yaml
    expected = "synthetic-main-secret"
    if selection == "main_explicit":
        explicit = main.with_name("main-explicit.yaml")
        explicit.write_text("shared: synthetic-main-explicit\n")
        main.write_text(f"secrets: {explicit}\n" + main.read_text())
        expected = "synthetic-main-explicit"
    elif selection in {"local", "explicit", "missing_explicit"}:
        app.with_name("secrets.yaml").write_text("shared: synthetic-local-secret\n")
        expected = "synthetic-local-secret"
        if selection in {"explicit", "missing_explicit"}:
            explicit = app.with_name("explicit.yaml")
            if selection == "explicit":
                explicit.write_text("shared: synthetic-explicit-secret\n")
                expected = "synthetic-explicit-secret"
            else:
                expected = "synthetic-main-secret"
            app.write_text(f"secrets: {explicit}\n" + app.read_text())
    model = MainConfig.from_config_file(main)
    with yaml_secret_context(model.appdaemon._yaml_secret_context):
        assert read_config_file(app)["app"]["credential"] == expected
    assert expected not in repr(model)
    assert expected not in repr(model.model_dump())
    if selection in {"main", "main_explicit", "missing_explicit"}:
        with pytest.raises(ConfigReadFailure):
            read_config_file(app)


@pytest.mark.parametrize("missing", ["file", "name", "local_name"])
def test_inherited_secrets_reject_missing_names_without_merging_local_files(inherited_yaml, missing):
    main, app = inherited_yaml
    if missing == "file":
        main.with_name("secrets.yaml").unlink()
    elif missing == "name":
        app.write_text(app.read_text().replace("!secret shared", "!secret absent"))
    else:
        app.with_name("secrets.yaml").write_text("other: synthetic-local-secret\n")
    model = MainConfig.from_config_file(main)
    with yaml_secret_context(model.appdaemon._yaml_secret_context), pytest.raises(ConfigReadFailure) as caught:
        read_config_file(app)
    assert isinstance(caught.value.__cause__, ValueError)
    assert "synthetic-" not in "".join(traceback.format_exception(caught.value))


def test_runtime_secret_contexts_and_deep_copies_keep_their_validated_snapshots(inherited_yaml):
    from appdaemon.utils.file.snapshot import capture_sources, sources_changed

    main, app = inherited_yaml
    with capture_sources() as old_sources:
        old = MainConfig.from_config_file(main)
    copied = old.model_copy(deep=True)
    main.with_name("secrets.yaml").write_text("shared: synthetic-replacement-secret\n")
    assert sources_changed(old_sources)
    with capture_sources() as new_sources:
        new = MainConfig.from_config_file(main)
    assert main.with_name("secrets.yaml") in new_sources
    with yaml_secret_context(old.appdaemon._yaml_secret_context):
        read_config_file(main)
    for model, expected in ((old, "synthetic-main-secret"), (copied, "synthetic-main-secret"), (new, "synthetic-replacement-secret")):
        with yaml_secret_context(model.appdaemon._yaml_secret_context):
            assert read_config_file(app)["app"]["credential"] == expected
    assert copied.appdaemon._yaml_secret_context is not old.appdaemon._yaml_secret_context
    with pytest.raises(ConfigReadFailure):
        read_config_file(app)


def test_application_local_secrets_do_not_replace_runtime_main_secrets(inherited_yaml):
    main, app = inherited_yaml
    model = MainConfig.from_config_file(main)
    local = app.with_name("secrets.yaml")
    local.write_text("shared: synthetic-local-secret\n")
    with yaml_secret_context(model.appdaemon._yaml_secret_context):
        assert read_config_file(app)["app"]["credential"] == "synthetic-local-secret"
        local.unlink()
        assert read_config_file(app)["app"]["credential"] == "synthetic-main-secret"


@pytest.mark.parametrize("content", ["credential: [synthetic-secret-value", "- synthetic-secret-value\n"])
def test_invalid_secrets_files_fail_without_logging_or_diagnosing_secret_values(inherited_yaml, caplog, content):
    main, _app = inherited_yaml
    main.with_name("secrets.yaml").write_text(content)
    with pytest.raises(ConfigReadFailure) as caught:
        MainConfig.from_config_file(main)
    assert "synthetic-secret-value" not in caplog.text
    assert "synthetic-secret-value" not in "".join(traceback.format_exception(caught.value))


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
