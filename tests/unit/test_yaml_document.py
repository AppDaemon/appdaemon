import logging
import stat
from pathlib import Path

import pytest
from appdaemon.exceptions import ConfigReadFailure, user_exception_block
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file.yaml import YamlSecretContext, yaml_secret_context
from appdaemon.utils.file.yaml_document import YamlDocumentError, YamlDocumentManager

pytestmark = [pytest.mark.ci, pytest.mark.unit]


MAIN_YAML = """\
# Retain this explanatory comment.
appdaemon:
  latitude: 0
  longitude: 0
  elevation: 0
  time_zone: UTC
http:
  password: !secret web_password
unknown_extension:
  option: "keep me"
"""


@pytest.fixture
def main_config(tmp_path: Path) -> Path:
    config = tmp_path / "appdaemon.yaml"
    config.write_text(MAIN_YAML)
    (tmp_path / "secrets.yaml").write_text("web_password: synthetic-document-secret\n")
    config.chmod(0o640)
    return config


def test_round_trip_edit_preserves_comments_unknown_fields_tags_and_permissions(main_config: Path):
    manager = YamlDocumentManager()
    document = manager.open(main_config)

    updated = manager.set_value(
        document,
        ("appdaemon", "latitude"),
        1,
        expected_revision=document.revision,
    )

    text = main_config.read_text()
    assert "# Retain this explanatory comment." in text
    assert "unknown_extension:" in text
    assert 'option: "keep me"' in text
    assert "!secret web_password" in text
    assert stat.S_IMODE(main_config.stat().st_mode) == 0o640
    assert updated.recovery_path is not None
    assert updated.recovery_path.read_bytes() == MAIN_YAML.encode()
    assert stat.S_IMODE(updated.recovery_path.stat().st_mode) == 0o600

    with yaml_secret_context(YamlSecretContext(main_config)):
        loaded = read_config_file(main_config)
    assert loaded["appdaemon"]["latitude"] == 1
    assert loaded["http"]["password"] == "synthetic-document-secret"
    assert "synthetic-document-secret" not in repr(updated)


def test_invalid_candidate_is_rejected_without_writing_or_leaking_secret(main_config: Path):
    manager = YamlDocumentManager()
    document = manager.open(main_config)

    with pytest.raises(YamlDocumentError, match="Configuration validation failed") as caught:
        manager.set_value(
            document,
            ("appdaemon", "latitude"),
            "synthetic-document-secret",
            expected_revision=document.revision,
        )

    assert main_config.read_text() == MAIN_YAML
    assert "synthetic-document-secret" not in str(caught.value)


def test_stale_document_revision_cannot_overwrite_external_changes(main_config: Path):
    manager = YamlDocumentManager()
    document = manager.open(main_config)
    main_config.write_text(MAIN_YAML.replace("latitude: 0", "latitude: 2"))

    with pytest.raises(YamlDocumentError, match="revision is stale"):
        manager.set_value(
            document,
            ("appdaemon", "latitude"),
            1,
            expected_revision=document.revision,
        )

    assert "latitude: 2" in main_config.read_text()


def test_editing_a_shared_alias_is_rejected(main_config: Path):
    main_config.write_text(
        """\
appdaemon:
  latitude: 0
  longitude: 0
  elevation: 0
  time_zone: UTC
shared: &shared
  value: 1
first: *shared
"""
    )
    manager = YamlDocumentManager()
    document = manager.open(main_config)

    with pytest.raises(YamlDocumentError, match="shared YAML alias"):
        manager.set_value(
            document,
            ("shared", "value"),
            2,
            expected_revision=document.revision,
        )

    assert "value: 1" in main_config.read_text()


def test_merge_key_edit_creates_a_local_override(main_config: Path):
    main_config.write_text(
        """\
defaults: &defaults
  latitude: 0
  longitude: 0
  elevation: 0
  time_zone: UTC
appdaemon:
  <<: *defaults
"""
    )
    manager = YamlDocumentManager()
    document = manager.open(main_config)

    manager.set_value(
        document,
        ("appdaemon", "latitude"),
        3,
        expected_revision=document.revision,
    )

    loaded = read_config_file(main_config)
    assert loaded["appdaemon"]["latitude"] == 3
    assert loaded["appdaemon"]["longitude"] == 0


def test_duplicate_yaml_keys_are_rejected_by_editor(main_config: Path):
    main_config.write_text(
        """\
appdaemon:
  latitude: 0
  latitude: 1
  longitude: 0
  elevation: 0
  time_zone: UTC
"""
    )

    with pytest.raises(YamlDocumentError, match="could not be parsed"):
        YamlDocumentManager().open(main_config)


def test_app_document_uses_core_app_validation(tmp_path: Path):
    app_config = tmp_path / "apps.yaml"
    app_config.write_text("lamp: {module: lamp, class: Lamp}\n")
    manager = YamlDocumentManager()
    document = manager.open(app_config, app_config=True)

    with pytest.raises(YamlDocumentError, match="Configuration validation failed"):
        manager.set_value(
            document,
            ("lamp", "module"),
            None,
            expected_revision=document.revision,
        )

    assert "module: lamp" in app_config.read_text()


def test_main_secret_resolution_is_validated_with_candidate_bytes(tmp_path: Path):
    config = tmp_path / "appdaemon.yaml"
    config.write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\nhttp: {password: !secret web_password}\n")
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text("web_password: synthetic-document-secret\n")
    manager = YamlDocumentManager()
    document = manager.open(config)

    updated = manager.set_value(
        document,
        ("appdaemon", "latitude"),
        4,
        expected_revision=document.revision,
    )

    assert updated.revision != document.revision
    assert "synthetic-document-secret" not in config.read_text()


def test_app_document_inherits_main_secrets_and_detects_secret_source_changes(tmp_path: Path):
    main = tmp_path / "appdaemon.yaml"
    main.write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\n")
    (tmp_path / "secrets.yaml").write_text("credential: synthetic-original-secret\n")
    app_config = tmp_path / "apps.yaml"
    app_config.write_text("lamp: {module: lamp, class: Lamp, credential: !secret credential}\n")
    manager = YamlDocumentManager(secret_context=YamlSecretContext(main))
    document = manager.open(app_config, app_config=True)
    (tmp_path / "secrets.yaml").write_text("credential: synthetic-new-secret\n")

    with pytest.raises(YamlDocumentError, match="sources changed"):
        manager.set_value(
            document,
            ("lamp", "class"),
            "NewLamp",
            expected_revision=document.revision,
        )

    assert "class: Lamp" in app_config.read_text()


def test_configuration_read_diagnostics_do_not_log_parser_causes(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    try:
        raise ValueError("synthetic-diagnostic-secret")
    except ValueError as cause:
        try:
            raise ConfigReadFailure(tmp_path / "appdaemon.yaml") from cause
        except ConfigReadFailure as error:
            with caplog.at_level(logging.ERROR, logger="config-diagnostic-test"):
                user_exception_block(logging.getLogger("config-diagnostic-test"), error, tmp_path)

    assert "Unable to read configuration file" in caplog.text
    assert "synthetic-diagnostic-secret" not in caplog.text
