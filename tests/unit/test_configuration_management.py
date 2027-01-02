import json
import shutil
import stat
import subprocess
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.configuration import ConfigurationError, ConfigurationManagement
from appdaemon.exceptions import ConfigReadFailure
from appdaemon.models.config.yaml import MainConfig
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file.yaml_document import YamlDocumentError, YamlDocumentManager

pytestmark = [pytest.mark.ci, pytest.mark.unit]

MAIN = """\
# owner comment
appdaemon:
  latitude: 0
  longitude: 0
  elevation: 0
  time_zone: UTC
  undocumented: synthetic-unknown-credential
http:
  password: !secret password
private_section:
  credential: synthetic-unknown-credential
"""


@pytest.fixture
def configuration(tmp_path):
    path = tmp_path / "appdaemon.yaml"
    path.write_text(MAIN)
    path.chmod(0o640)
    (tmp_path / "secrets.yaml").write_text("password: synthetic-private-password\n")
    active = MainConfig.from_config_file(path)
    return path, active, ConfigurationManagement(active, explicit_selection=False)


def edit(value, path=None, action="set"):
    return {"path": path or ["appdaemon", "latitude"], "action": action, "value": value}


def test_inspection_reports_known_configuration_location_and_discovery(configuration):
    path, active, manager = configuration
    (path.parent / "appdaemon.toml").write_text("# competing fixture\n")
    info = manager.execute({"action": "inspect"})["file_info"]
    assert info == {
        "path": str(path),
        "directory": str(active.appdaemon.config_dir),
        "startup_path": str(path),
        "competing_files": [str(path.parent / "appdaemon.toml")],
    }
    explicit = ConfigurationManagement(active, explicit_selection=True)
    assert "competing_files" not in explicit.execute({"action": "inspect"})["file_info"]


def test_metadata_discovers_logs_added_to_saved_configuration(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  first:\n    name: Kitchen\n    filename: /tmp/kitchen.log\n  second:\n    name: Garden\n    filename: /tmp/garden.log\n")

    metadata = manager.execute({"action": "metadata"})
    inspected = manager.execute({"action": "inspect"})

    paths = {tuple(field["path"]) for field in metadata["fields"]}
    assert ("logs", "first", "filename") in paths
    assert ("logs", "second", "filename") in paths
    assert inspected["values"]["logs.first.name"] == "Kitchen"
    assert inspected["values"]["logs.second.name"] == "Garden"


def test_log_filter_default_matches_runtime_for_absent_setting(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  custom:\n    name: Custom\n")
    field = next(field for field in manager.execute({"action": "metadata"})["fields"]
                 if field["path"] == ["logs", "custom", "filter_timeout"])
    inspected = manager.execute({"action": "inspect"})
    assert field["default"] == 0.1
    assert inspected["effective_values"]["logs.custom.filter_timeout"] == 0.1


def test_preview_is_synthetic_and_does_not_modify_saved_configuration(configuration):
    path, _, manager = configuration
    before = path.read_bytes()
    result = manager.execute({
        "action": "preview",
        "preview": {
            "log_format": "{appname}: {message}", "date_format": "%Y",
            "output_format": "text", "destination": "stdout", "level_prefix": None,
        },
    })
    assert result == {"valid": True, "output": "ExampleApp: Example log message"}
    assert path.read_bytes() == before


def test_validation_reports_candidate_restart_requirements_without_applying(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    edits = [
        edit("{message}", ["logs", "main_log", "format"]),
        edit(1, ["appdaemon", "elevation"]),
    ]
    before = path.read_bytes()
    result = manager.execute({"action": "validate", "expected_revision": revision, "edits": edits})
    assert result["valid"]
    assert result["restart_required_sections"] == ["logs"]
    assert result["restart_required_fields"] == ["logs.main_log.format"]
    assert path.read_bytes() == before


def test_candidate_reports_preexisting_restart_requirement_separately(configuration):
    _, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    saved = manager.execute({
        "action": "save", "expected_revision": revision,
        "edits": [edit("{message}", ["logs", "main_log", "format"])],
    })
    result = manager.execute({
        "action": "validate", "expected_revision": saved["revision"],
        "edits": [edit(1, ["appdaemon", "elevation"])],
    })
    assert result["restart_required_sections"] == ["logs"]
    assert result["restart_required_fields"] == []


def test_candidate_reverting_a_saved_log_change_to_active_needs_no_restart(configuration):
    path, _, _ = configuration
    path.write_text(MAIN + "\nlogs:\n  main_log:\n    filename: STDOUT\n")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    revision = manager.execute({"action": "inspect"})["revision"]
    saved = manager.execute({
        "action": "save", "expected_revision": revision,
        "edits": [edit("{message}", ["logs", "main_log", "format"])],
    })
    result = manager.execute({
        "action": "validate", "expected_revision": saved["revision"],
        "edits": [edit(None, ["logs", "main_log", "format"], "clear")],
    })
    assert result["restart_required_sections"] == []
    assert result["restart_required_fields"] == []


def test_staged_log_definition_saves_through_managed_configuration(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    edits = [
        edit({}, ["logs", "custom"]),
        edit("Custom", ["logs", "custom", "name"]),
        edit("/tmp/custom.log", ["logs", "custom", "filename"]),
    ]
    assert manager.execute({"action": "validate", "expected_revision": revision, "edits": edits})["valid"]
    saved = manager.execute({"action": "save", "expected_revision": revision, "edits": edits})
    assert saved["values"]["logs.custom.name"] == "Custom"
    assert saved["fields_status"]["logs.custom.filename"]["present"]
    assert read_config_file(path)["logs"]["custom"]["name"] == "Custom"
    assert read_config_file(path)["logs"]["custom"]["filename"] == "/tmp/custom.log"


@pytest.mark.parametrize("key", ["main_log", "error_log", "access_log", "diag_log", "audit"])
def test_safe_system_log_reset_restores_implicit_omission(configuration, key):
    path, _, manager = configuration
    path.write_text(MAIN + f"\nlogs:\n  {key}:\n    filename: STDERR\n    format: '{{message}}'\n")
    inspection = manager.execute({"action": "inspect"})
    assert key in inspection["reset_omittable_system_logs"]
    edits = [{"path": ["logs", key], "action": "reset_system"}]
    assert manager.execute({"action": "validate", "expected_revision": inspection["revision"], "edits": edits})["valid"]
    manager.execute({"action": "save", "expected_revision": inspection["revision"], "edits": edits})
    assert key not in (read_config_file(path).get("logs") or {})


@pytest.mark.parametrize("mapping", [
    "name: Special\n    filename: STDERR",
    "extra: retained\n    filename: STDERR",
    "filename: STDERR # keep this comment",
    "filename: !secret log_path",
    "filename: '!secret log_path'",
    "filename: '!env LOG_PATH'",
    "filename: 'https://user:password@example.test/log'",
])
def test_system_reset_cannot_omit_a_mapping_with_preserved_content(configuration, mapping):
    path, _, manager = configuration
    path.write_text(MAIN + f"\nlogs:\n  access_log:\n    {mapping}\n")
    (path.parent / "secrets.yaml").write_text("password: synthetic-private-password\nlog_path: STDERR\n")
    before = path.read_bytes()
    inspection = manager.execute({"action": "inspect"})
    assert "access_log" not in inspection["reset_omittable_system_logs"]
    with pytest.raises(ConfigurationError):
        manager.execute({
            "action": "save", "expected_revision": inspection["revision"],
            "edits": [{"path": ["logs", "access_log"], "action": "reset_system"}],
        })
    assert path.read_bytes() == before


def test_system_reset_rejects_shared_yaml_alias(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  access_log: &shared\n    filename: STDERR\n  diag_log: *shared\n")
    before = path.read_bytes()
    inspection = manager.execute({"action": "inspect"})
    assert "access_log" not in inspection["reset_omittable_system_logs"]
    with pytest.raises(ConfigurationError):
        manager.execute({
            "action": "save", "expected_revision": inspection["revision"],
            "edits": [{"path": ["logs", "access_log"], "action": "reset_system"}],
        })
    assert path.read_bytes() == before


def test_system_reset_can_be_followed_by_an_intentional_override(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  access_log:\n    filename: STDERR\n")
    inspection = manager.execute({"action": "inspect"})
    edits = [
        {"path": ["logs", "access_log"], "action": "reset_system"},
        edit("{message}", ["logs", "access_log", "format"]),
    ]
    manager.execute({"action": "save", "expected_revision": inspection["revision"], "edits": edits})
    assert read_config_file(path)["logs"]["access_log"] == {"format": "{message}"}


def test_system_reset_keeps_system_references_and_rejects_plain_removal(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  access_log:\n    filename: STDERR\n")
    app_dir = path.parent / "apps"
    app_dir.mkdir()
    (app_dir / "apps.yaml").write_text("example:\n  module: example\n  class: Example\n  log: access_log\n")
    revision = manager.execute({"action": "inspect"})["revision"]
    with pytest.raises(ConfigurationError):
        manager.execute({
            "action": "save", "expected_revision": revision,
            "edits": [{"path": ["logs", "access_log"], "action": "clear"}],
        })
    manager.execute({
        "action": "save", "expected_revision": revision,
        "edits": [{"path": ["logs", "access_log"], "action": "reset_system"}],
    })
    assert read_config_file(app_dir / "apps.yaml")["example"]["log"] == "access_log"


def test_log_clone_preserves_unknown_fields_and_references_and_uses_source_draft(configuration):
    path, _, manager = configuration
    path.write_text(
        MAIN + "\nlogs:\n  original:\n    name: Original\n    filename: !secret log_path\n"
        "    format: '{message}'\n    log_size: 9007199254740993\n    extension_setting:\n      nested: preserved\n"
    )
    (path.parent / "secrets.yaml").write_text("password: synthetic-private-password\nlog_path: STDOUT\n")
    revision = manager.execute({"action": "inspect"})["revision"]
    edits = [
        edit("{levelname}: {message}", ["logs", "original", "format"]),
        {"path": ["logs", "copy"], "action": "clone", "source": "original"},
        edit("Copy", ["logs", "copy", "name"]),
        edit("{levelname}: {message}", ["logs", "copy", "format"]),
    ]
    assert manager.execute({"action": "validate", "expected_revision": revision, "edits": edits})["valid"]
    manager.execute({"action": "save", "expected_revision": revision, "edits": edits})
    raw = path.read_text()
    assert raw.count("!secret log_path") == 2
    saved = read_config_file(path)
    assert saved["logs"]["copy"] == {
        "name": "Copy", "filename": "STDOUT", "format": "{levelname}: {message}", "log_size": 9007199254740993,
        "extension_setting": {"nested": "preserved"},
    }


@pytest.mark.parametrize("materialize, expected_filename", [(False, "STDERR"), (True, "STDOUT")])
def test_clone_implicit_alias_uses_correct_saved_or_materialized_base(configuration, materialize, expected_filename):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  main_log:\n    filename: STDERR\n")
    revision = manager.execute({"action": "inspect"})["revision"]
    edits = [
        {"path": ["logs", "copy"], "action": "clone", "source": "access_log", "materialize": materialize},
        edit("Copy", ["logs", "copy", "name"]),
    ]
    manager.execute({"action": "save", "expected_revision": revision, "edits": edits})
    assert read_config_file(path)["logs"]["copy"].get("filename", "STDOUT") == expected_filename


def test_resetting_cloned_fields_does_not_change_source(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  original:\n    name: Original\n    format: '{message}'\n")
    revision = manager.execute({"action": "inspect"})["revision"]
    edits = [
        {"path": ["logs", "copy"], "action": "clone", "source": "original"},
        edit("Copy", ["logs", "copy", "name"]),
        edit(None, ["logs", "copy", "format"], "clear"),
    ]
    manager.execute({"action": "save", "expected_revision": revision, "edits": edits})
    logs = read_config_file(path)["logs"]
    assert logs["original"]["format"] == "{message}"
    assert "format" not in logs["copy"]


def test_log_clone_does_not_break_existing_yaml_aliases(configuration):
    path, _, manager = configuration
    path.write_text(
        MAIN + "\nlogs:\n  original:\n    name: Original\n    extra: &settings\n      example: retained\n"
        "  other:\n    name: Other\n    extra: *settings\n"
    )
    revision = manager.execute({"action": "inspect"})["revision"]
    edits = [
        {"path": ["logs", "copy"], "action": "clone", "source": "original"},
        edit("Copy", ["logs", "copy", "name"]),
    ]
    manager.execute({"action": "save", "expected_revision": revision, "edits": edits})
    result = read_config_file(path)["logs"]
    assert result["original"]["extra"] == result["other"]["extra"] == result["copy"]["extra"] == {"example": "retained"}


@pytest.mark.parametrize("target, action", [("original", "clone"), ("original", "set"), ("main_log", "clone")])
def test_log_creation_rejects_existing_or_reserved_target(configuration, target, action):
    path, _, manager = configuration
    path.write_text(MAIN + "\nlogs:\n  original:\n    name: Original\n")
    revision = manager.execute({"action": "inspect"})["revision"]
    operation = {"path": ["logs", target], "action": action}
    operation.update({"source": "original"} if action == "clone" else {"value": {}})
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "validate", "expected_revision": revision, "edits": [operation]})
    assert read_config_file(path)["logs"] == {"original": {"name": "Original"}}


def test_log_removal_lists_configured_references_and_rechecks_at_save(configuration):
    path, _, _ = configuration
    path.write_text(
        MAIN.replace("  latitude: 0", "  plugins:\n    example:\n      type: custom\n      log: custom\n  latitude: 0")
        + "\nlogs:\n  custom:\n    name: Custom\n    filename: STDOUT\n"
    )
    apps = path.parent / "apps"
    apps.mkdir()
    app_config = apps / "apps.yaml"
    app_config.write_text("light_app:\n  module: example\n  class: Example\n  log: custom\n")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    revision = manager.execute({"action": "inspect"})["revision"]
    references = manager.execute({"action": "log_references", "log_key": "custom"})["references"]
    assert {item["kind"] for item in references} == {"app", "plugin"}
    assert any(item["name"] == "light_app" and item["location"].endswith("apps.yaml:light_app.log") for item in references)
    assert any(item["name"] == "example" and item["location"].endswith("appdaemon.yaml:appdaemon.plugins.example.log") for item in references)
    removal = {"expected_revision": revision, "edits": [edit(None, ["logs", "custom"], "clear")]}
    validation = manager.execute({"action": "validate", **removal})
    assert not validation["valid"]
    assert any(error["code"] == "log_referenced" for error in validation["errors"])
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "save", **removal})
    assert "custom" in read_config_file(path)["logs"]


def test_log_removal_rechecks_app_references_after_validation(configuration):
    path, _, _ = configuration
    path.write_text(MAIN + "\nlogs:\n  custom:\n    name: Custom\n")
    apps = path.parent / "apps"
    apps.mkdir()
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    revision = manager.execute({"action": "inspect"})["revision"]
    assert manager.execute({"action": "log_references", "log_key": "custom"})["references"] == []
    removal = {"expected_revision": revision, "edits": [edit(None, ["logs", "custom"], "clear")]}
    assert manager.execute({"action": "validate", **removal})["valid"]
    (apps / "apps.yaml").write_text("light_app:\n  module: example\n  class: Example\n  log: custom\n")
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "save", **removal})
    assert "custom" in read_config_file(path)["logs"]


def test_log_references_report_included_source_locations(configuration):
    path, _, _ = configuration
    plugin_source = path.parent / "plugin-include.yaml"
    plugin_source.write_text("example:\n  type: custom\n  log: custom\n")
    app_source = path.parent / "app-include.yaml"
    app_source.write_text("module: example\nclass: Example\nlog: custom\n")
    apps = path.parent / "apps"
    apps.mkdir()
    (apps / "apps.yaml").write_text(f"light_app: !include {app_source}\n")
    path.write_text(
        MAIN.replace("  latitude: 0", f"  plugins: !include {plugin_source}\n  latitude: 0")
        + "\nlogs:\n  custom:\n    name: Custom\n"
    )
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    references = manager.execute({"action": "log_references", "log_key": "custom"})["references"]
    assert {item["location"] for item in references} == {
        f"{plugin_source}:example.log", f"{app_source}:log",
    }


def test_log_removal_fails_closed_when_app_configuration_is_unreadable(configuration, monkeypatch):
    import os

    path, _, _ = configuration
    path.write_text(MAIN + "\nlogs:\n  custom:\n    name: Custom\n")
    apps = path.parent / "apps"
    apps.mkdir()
    app_config = apps / "apps.yaml"
    app_config.write_text("light_app:\n  module: example\n  class: Example\n  log: custom\n")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    revision = manager.execute({"action": "inspect"})["revision"]
    access = os.access
    monkeypatch.setattr(os, "access", lambda target, mode: False if target == app_config else access(target, mode))
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "log_references", "log_key": "custom"})
    validation = manager.execute({
        "action": "validate", "expected_revision": revision,
        "edits": [edit(None, ["logs", "custom"], "clear")],
    })
    assert not validation["valid"]
    assert "could not be checked" in validation["errors"][0]["message"]
    assert "custom" in read_config_file(path)["logs"]


def test_log_destination_validation_rejects_file_with_syslog_prefix(configuration):
    path, _, _ = configuration
    path.write_text(MAIN + "\nlogs:\n  custom:\n    name: Custom\n    filename: STDOUT\n    level_prefix: syslog\n")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    revision = manager.execute({"action": "inspect"})["revision"]
    request = {
        "expected_revision": revision,
        "edits": [edit("/tmp/custom.log", ["logs", "custom", "filename"])],
    }

    validation = manager.execute({"action": "validate", **request})
    assert not validation["valid"]
    assert validation["errors"][0]["path"] == ["logs", "custom", "level_prefix"]
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "save", **request})
    assert read_config_file(path)["logs"]["custom"]["filename"] == "STDOUT"
    request["edits"].append(edit(None, ["logs", "custom", "level_prefix"], "clear"))
    assert manager.execute({"action": "validate", **request})["valid"]


def test_reload_keeps_process_logging_snapshot_for_pending_differences(configuration):
    path, _, _ = configuration
    path.write_text(MAIN + "\nlogs:\n  main_log:\n    level: WARNING\n")
    startup = MainConfig.from_config_file(path)
    path.write_text(MAIN + "\nlogs:\n  main_log:\n    level: DEBUG\n")
    reloaded = MainConfig.from_config_file(path)
    manager = ConfigurationManagement(reloaded, explicit_selection=False, logging_active=startup)

    inspected = manager.execute({"action": "inspect"})

    assert inspected["pending"]
    assert inspected["active_values"]["logs.main_log.level"] == "WARNING"
    assert inspected["effective_values"]["logs.main_log.level"] == "DEBUG"
    assert "logs.main_log.level" in inspected["changed_fields"]


def test_restart_required_tracks_process_owned_settings(configuration):
    path, _, manager = configuration
    initial = manager.execute({"action": "inspect"})
    assert initial["restart_required_fields"] == []

    path.write_text(MAIN.replace("latitude: 0", "latitude: 1"))
    assert manager.execute({"action": "inspect"})["restart_required_fields"] == []

    path.write_text(MAIN.replace("  latitude:", "  module_debug:\n    synthetic: DEBUG\n  latitude:"))
    assert "appdaemon.module_debug" in manager.execute({"action": "inspect"})["restart_required_fields"]

    path.write_text(MAIN + "\nlogs:\n  main_log:\n    level: WARNING\n")
    inspection = manager.execute({"action": "inspect"})
    assert "logs.main_log.level" in inspection["restart_required_fields"]

    path.write_text(MAIN + "\nlogs:\n  main_log:\n    level: WARNING\n")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    path.write_text(MAIN + "\nlogs:\n  main_log:\n    level: WARNING\n    unrecognized_setting: value\n")
    inspection = manager.execute({"action": "inspect"})
    assert inspection["restart_required_fields"] == ["logs"]

    path.write_text(MAIN + "\nlogs:\n  main_log:\n    level: WARNING\n")
    assert manager.execute({"action": "inspect"})["restart_required_fields"] == []


def test_restart_comparison_respects_module_debug_cli_overrides(configuration):
    path, active, _ = configuration
    active._startup_normalized = True
    active.appdaemon.module_debug.root = {"synthetic": "DEBUG"}
    manager = ConfigurationManagement(
        active, explicit_selection=False, module_debug_overrides={"synthetic": "DEBUG"},
    )
    assert manager.execute({"action": "inspect"})["restart_required_fields"] == []
    path.write_text(MAIN.replace("  latitude:", "  module_debug:\n    synthetic: WARNING\n  latitude:"))
    assert manager.execute({"action": "inspect"})["restart_required_fields"] == []


def test_inspection_respects_global_cli_log_level_override(configuration):
    path, active, _ = configuration
    active._startup_normalized = True
    active.appdaemon.loglevel = "DEBUG"
    active.appdaemon.module_debug.root = {}
    manager = ConfigurationManagement(
        active, explicit_selection=False, loglevel_override="DEBUG",
    )
    assert not manager.execute({"action": "inspect"})["pending"]
    path.write_text(MAIN.replace("  latitude:", "  loglevel: ERROR\n  latitude:"))
    inspected = manager.execute({"action": "inspect"})
    assert not inspected["pending"]
    assert "appdaemon.loglevel" not in inspected["changed_fields"]


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("OpenSSL is needed for isolated PEM validation")
    directory = tmp_path_factory.mktemp("managed-tls")
    cert, key = directory / "certificate.pem", directory / "private.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost", "-days", "1"],
        check=True,
        capture_output=True,
    )
    encrypted = directory / "encrypted.pem"
    subprocess.run(["openssl", "pkey", "-in", str(key), "-aes256", "-passout", "pass:synthetic-test-only", "-out", str(encrypted)], check=True, capture_output=True)
    wrong_key = directory / "wrong.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(wrong_key)], check=True, capture_output=True)
    return cert, key, encrypted, wrong_key


@pytest.mark.parametrize("enabled", [None, True, False])
@pytest.mark.parametrize("pair", [False, True])
def test_tls_activation_preserves_automatic_and_explicit_semantics(enabled, pair):
    from appdaemon.models.config.http import HTTPConfig
    from pydantic import ValidationError

    values = {"ssl_enabled": enabled, **({"ssl_certificate": "synthetic-cert.pem", "ssl_key": "synthetic-key.pem"} if pair else {})}
    if enabled is True and not pair:
        with pytest.raises(ValidationError):
            HTTPConfig(**values)
    else:
        model = HTTPConfig(**values)
        assert model.tls_enabled is (pair if enabled is None else enabled)
        if not model.tls_enabled:
            assert model.create_ssl_context() is None


@pytest.mark.parametrize("source_flag", ["", "  ssl_enabled: null\n"])
def test_explicit_tls_enablement_checks_pem_and_avoids_false_pending(configuration, tls_files, source_flag):
    path, _, _ = configuration
    cert, key, _, _ = tls_files
    original = MAIN.replace("  password:", f"  ssl_certificate: {cert}\n  ssl_key: {key}\n{source_flag}  password:")
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["fields_status"]["http.ssl_enabled"]["automatic_value"] is True
    assert inspected["effective_values"]["http.ssl_enabled"] is True
    assert inspected["values"].get("http.ssl_enabled") is None
    request = {"expected_revision": inspected["revision"], "edits": [edit(True, ["http", "ssl_enabled"])]}
    assert manager.execute({"action": "validate", **request})["valid"]
    saved = manager.execute({"action": "save", **request})
    assert saved["values"]["http.ssl_enabled"] is True
    assert not saved["pending"]
    assert read_config_file(path)["http"]["ssl_key"] == str(key)


@pytest.mark.parametrize("invalid_key", [2, 3, None])
def test_explicit_tls_rejects_invalid_pem_without_sensitive_diagnostics(configuration, tls_files, invalid_key):
    path, _, _ = configuration
    cert, key, encrypted, wrong = tls_files
    selected = (cert, key, encrypted, wrong)[invalid_key] if invalid_key is not None else key.parent / "unreadable-missing.pem"
    path.write_text(MAIN.replace("  password:", f"  ssl_certificate: {cert}\n  ssl_key: {selected}\n  password:"))
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    inspected = manager.execute({"action": "inspect"})
    request = {"expected_revision": inspected["revision"], "edits": [edit(True, ["http", "ssl_enabled"])]}
    result = manager.execute({"action": "validate", **request})
    assert not result["valid"]
    assert result["errors"][0]["code"] == "invalid_certificate"
    assert str(cert) not in json.dumps(result) and str(selected) not in json.dumps(result)
    with pytest.raises(ConfigurationError) as error:
        manager.execute({"action": "save", **request})
    assert error.value.code == "validation_failed"


def test_tls_downgrade_preserves_references_and_unrelated_saves_do_not_load_pem(configuration, monkeypatch):
    path, _, _ = configuration
    original = MAIN.replace("  password:", "  ssl_certificate: !secret certificate\n  ssl_key: !secret key\n  password:")
    path.write_text(original)
    secrets = path.parent / "secrets.yaml"
    secrets.write_text(secrets.read_text() + "certificate: synthetic-unreadable-cert.pem\nkey: synthetic-unreadable-key.pem\n")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    inspected = manager.execute({"action": "inspect"})
    saved = manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit(1)]})
    assert "ssl_certificate: !secret certificate" in path.read_text()
    monkeypatch.setenv("SYNTHETIC_TLS", "false")
    request = {"expected_revision": saved["revision"], "edits": [{"path": ["http", "ssl_enabled"], "action": "reference", "reference": "env_var", "key": "SYNTHETIC_TLS"}]}
    assert manager.execute({"action": "validate", **request})["tls_downgrade"] is True
    saved = manager.execute({"action": "save", **request})
    assert saved["effective_values"]["http.ssl_enabled"] is False
    assert saved["active_values"]["http.ssl_enabled"] is True
    assert saved["pending"]
    assert "ssl_key: !secret key" in path.read_text()
    assert "ssl_enabled: !env_var SYNTHETIC_TLS" in path.read_text()


@pytest.mark.parametrize("action", ["validate", "save"])
def test_obsolete_connectivity_flags_are_not_managed_mutations(configuration, action):
    path, _, manager = configuration
    original = MAIN.replace("  undocumented:", "  api_key: synthetic-manual-only\n  threads: 2\n  undocumented:")
    path.write_text(original)
    revision = manager.execute({"action": "inspect"})["revision"]
    for name in ("api_port", "api_key", "threads", "use_stream", "invalid_config_warnings"):
        with pytest.raises(ConfigurationError):
            manager.execute({"action": action, "expected_revision": revision, "edits": [edit(None, ["appdaemon", name], "clear")]})
        assert path.read_text() == original


@pytest.mark.parametrize("mode,transport,valid", [("managed", "ws", True), ("managed", "socketio", False), ("managed_legacy", "sockjs", False), ("legacy", "sockjs", True)])
def test_stream_transport_validation_matches_selected_runtime(configuration, mode, transport, valid):
    from pydantic import ValidationError

    path, _, _ = configuration
    path.write_text(MAIN.replace("  password:", f"  transport: {transport}\n  password:") + f"auth:\n  mode: {mode}\n")
    if valid:
        assert MainConfig.from_config_file(path).http.transport == transport
    else:
        with pytest.raises(ValidationError, match="Managed authentication requires WebSocket"):
            MainConfig.from_config_file(path)


@pytest.mark.parametrize("tls_version", ["auto", "1.2"])
@pytest.mark.asyncio
async def test_runtime_snapshot_precedes_mqtt_constructor_normalization(tmp_path, monkeypatch, tls_version):
    import asyncio

    import appdaemon.__main__ as main_module
    from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin

    path = tmp_path / "appdaemon.yaml"
    original = f"appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\n  plugins:\n    broker:\n      type: mqtt\n      tls_version: '{tls_version}'\n"
    path.write_text(original)
    model = MainConfig.from_config_file(path)

    class Runtime:
        def __init__(self, logging, loop, config, *_args, **_kwargs):
            self.logging = logging
            self.config = config
            self.admin_loop = SimpleNamespace(configure_legacy=lambda *_args: None)
            self.initialize = AsyncMock()
            self.apps_enabled = False
            self.plugin = MqttPlugin(self, "broker", config.plugins["broker"])

        def require_runtime_work(self):
            pass

    monkeypatch.setattr(main_module, "AppDaemon", Runtime)
    main = main_module.ADMain.__new__(main_module.ADMain)
    main.args = Namespace(configfile=str(path))
    main.model = model
    main.logging = MagicMock()
    main.logger = MagicMock()
    main.loop = asyncio.get_running_loop()
    previous_handler = main.loop.get_exception_handler()
    try:
        runtime = await main._initialize_runtime(model)
        assert model.appdaemon.plugins["broker"].tls_version != tls_version
        inspected = runtime.configuration_management.execute({"action": "inspect"})
        assert inspected["changed_fields"] == []
        assert not inspected["pending"]
        path.write_text(original.replace("type: mqtt", "type: mqtt\n      client_port: 1884"))
        changed = runtime.configuration_management.execute({"action": "inspect"})
        assert changed["pending"]
        assert changed["changed_fields"] == ["appdaemon.plugins"]
    finally:
        main.loop.set_exception_handler(previous_handler)
        if hasattr(main, "AD"):
            main.AD.plugin.stop()


def test_mqtt_credential_changes_remain_pending_without_exposing_bytes(tmp_path):
    path = tmp_path / "appdaemon.yaml"
    original = "appdaemon:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n  time_zone: UTC\n  plugins:\n    broker:\n      type: mqtt\n      client_password: synthetic-original-password\n"
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    assert not manager.execute({"action": "inspect"})["pending"]
    path.write_text(original.replace("synthetic-original-password", "synthetic-replaced-password"))
    inspected = manager.execute({"action": "inspect"})
    assert inspected["pending"]
    assert inspected["changed_fields"] == ["appdaemon.plugins"]
    assert "synthetic-" not in json.dumps(inspected)


def test_inspection_redacts_credentials_and_unknown_fields(configuration):
    path, active, manager = configuration
    response = manager.execute({"action": "inspect"})
    serialized = json.dumps(response)
    assert "synthetic-" not in serialized
    assert response["fields_status"]["http.password"]["reference"] == {"kind": "secret", "key": "password"}
    assert "http.password" not in response["values"]
    assert "http.password" not in response["active_values"]
    assert "http.password" not in response["effective_values"]
    assert not response["pending"]
    assert response["active_values"]["appdaemon.latitude"] == active.appdaemon.latitude
    assert response["fields_status"]["appdaemon.config_file"]["editable"] is False
    assert response["file_info"]["path"] == str(path)
    assert str(path) not in json.dumps({key: value for key, value in response.items() if key != "file_info"})


@pytest.mark.parametrize("separate_config_dir", [False, True])
def test_inspection_compares_normalized_values_in_the_actual_startup_directory(tmp_path, separate_config_dir):
    from appdaemon.__main__ import parse_config

    path = tmp_path / "appdaemon.yaml"
    path.write_text('appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC, app_dir: ./apps}\nhttp: {url: "http://127.0.0.1:5151"}\n')
    config_dir = tmp_path / "installation" if separate_config_dir else tmp_path
    config_dir.mkdir(exist_ok=True)
    active = parse_config(
        Namespace(
            configfile=str(path),
            config=str(config_dir),
            write_toml=False,
            timewarp=None,
            starttime=None,
            endtime=None,
            debug=None,
            moduledebug=None,
            profiledash=False,
        ),
        fatal=False,
    )
    manager = ConfigurationManagement(active, explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    assert not inspected["pending"]
    assert inspected["changed_fields"] == []
    assert inspected["values"]["http.url"] == "http://127.0.0.1:5151"
    assert inspected["effective_values"]["http.url"] == inspected["active_values"]["http.url"] == "http://127.0.0.1:5151/"
    assert inspected["values"]["appdaemon.app_dir"] == "./apps"
    assert inspected["effective_values"]["appdaemon.app_dir"] == str(config_dir / "apps")
    assert inspected["effective_values"]["appdaemon.app_dir"] == inspected["active_values"]["appdaemon.app_dir"]
    saved = manager.execute(
        {
            "action": "save",
            "expected_revision": inspected["revision"],
            "edits": [edit("http://127.0.0.1:5152", ["http", "url"])],
        }
    )
    assert saved["pending"]
    assert saved["changed_fields"] == ["http.url"]
    assert read_config_file(path)["appdaemon"]["app_dir"] == "./apps"


def test_validate_and_save_batch_do_not_apply(configuration):
    path, active, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    request = {"expected_revision": revision, "edits": [edit(12), edit(34, ["appdaemon", "longitude"])]}
    validated = manager.execute({"action": "validate", **request})
    assert validated == {
        "valid": True, "errors": [], "changes": ["appdaemon.latitude", "appdaemon.longitude"],
        "restart_required_fields": [], "restart_required_sections": [],
    }
    assert path.read_text() == MAIN
    assert list(path.parent.glob(".*.recovery-*")) == []
    saved = manager.execute({"action": "save", **request})
    assert saved["saved"] and saved["pending"]
    assert saved["values"]["appdaemon.latitude"] == 12
    assert saved["active_values"]["appdaemon.latitude"] == 0
    assert saved["changed_fields"] == ["appdaemon.latitude", "appdaemon.longitude"]
    assert active.appdaemon.latitude == 0
    assert "# owner comment" in path.read_text()
    assert "synthetic-unknown-credential" in path.read_text()
    assert "!secret password" in path.read_text()
    (recovery,) = path.parent.glob(".*.recovery-*")
    assert recovery.read_text() == MAIN
    assert stat.S_IMODE(recovery.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_invalid_batch_and_diagnostics_are_nondestructive(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    response = manager.execute(
        {
            "action": "validate",
            "expected_revision": revision,
            "edits": [edit(12), edit("synthetic-secret-input", ["appdaemon", "longitude"])],
        }
    )
    assert not response["valid"]
    assert response["errors"][0]["path"] == ["appdaemon", "longitude"]
    assert "synthetic-secret-input" not in json.dumps(response)
    assert path.read_text() == MAIN


@pytest.mark.parametrize("change", ["main", "secrets"])
def test_revision_detects_external_source_changes(configuration, change):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    if change == "main":
        path.write_text(MAIN + "# external\n")
    else:
        path.with_name("secrets.yaml").write_text("password: changed-private-password\n")
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "save", "expected_revision": revision, "edits": [edit(2)]})
    assert caught.value.code == "conflict"
    assert "latitude: 0" in path.read_text()


def test_credential_keep_replace_clear_reference_and_active_identity(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    result = manager.execute({"action": "save", "expected_revision": revision, "edits": [edit("new-private-value", ["http", "password"])]})
    assert result["pending"]
    assert result["changed_fields"] == ["http.password"]
    assert "new-private-value" not in json.dumps(result)
    assert read_config_file(path)["http"]["password"] == "new-private-value"
    result = manager.execute({"action": "save", "expected_revision": result["revision"], "edits": [{"path": ["http", "password"], "action": "clear"}]})
    assert "password" not in read_config_file(path)["http"]
    result = manager.execute(
        {
            "action": "save",
            "expected_revision": result["revision"],
            "edits": [
                {
                    "path": ["http", "password"],
                    "action": "reference",
                    "reference": "secret",
                    "key": "password",
                }
            ],
        }
    )
    assert "!secret password" in path.read_text()
    assert not result["pending"]


@pytest.mark.parametrize(
    "section,defaulted",
    [
        ("", True),
        ("storage: {url: null}\n", True),
        ("storage: {url: !secret database}\n", False),
    ],
)
def test_database_provenance_is_safe_and_distinguishes_default_from_custom(configuration, section, defaulted):
    path, _, _ = configuration
    (path.parent / "secrets.yaml").write_text("password: synthetic-private-password\ndatabase: sqlite+aiosqlite:///synthetic-private.db\n")
    path.write_text(MAIN + section)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["fields_status"]["storage.url"]["using_default"] is defaulted
    assert "storage.url" not in inspected["values"]
    assert "storage.url" not in inspected["active_values"]
    assert "synthetic-private" not in json.dumps(inspected)


def test_resetting_database_connection_restores_default_synchronization(configuration):
    path, _, manager = configuration
    path.write_text(MAIN + "storage: {url: sqlite+aiosqlite:///synthetic-review.db}\n")
    custom = manager.execute({"action": "inspect"})
    assert custom["pending"]
    assert not custom["fields_status"]["storage.url"]["using_default"]
    path.write_text(MAIN + "storage: {}\n")
    reset = manager.execute({"action": "inspect"})
    assert read_config_file(path)["storage"] == {}
    assert reset["fields_status"]["storage.url"]["using_default"]
    assert not reset["pending"]
    assert "storage.url" not in reset["changed_fields"]


@pytest.mark.parametrize("action", ["validate", "save"])
def test_storage_and_obsolete_flags_cannot_be_mutated_but_manual_configuration_is_retained(configuration, action):
    path, _, _ = configuration
    original = MAIN.replace("  undocumented:", "  missing_app_warnings: false\n  undocumented:") + "storage:\n  url: !secret database\n  opaque: {nested: retained}\n"
    path.write_text(original)
    (path.parent / "secrets.yaml").write_text("password: synthetic-private-password\ndatabase: sqlite+aiosqlite:///synthetic-private.db\n")
    active = MainConfig.from_config_file(path)
    manager = ConfigurationManagement(active, explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    edits = [
        edit("sqlite+aiosqlite:///replacement.db", ["storage", "url"]),
        {"path": ["storage", "url"], "action": "clear"},
        {"path": ["storage", "url"], "action": "reference", "reference": "env_var", "key": "SYNTHETIC_DB"},
        edit(True, ["appdaemon", "missing_app_warnings"]),
    ]
    for proposed in edits:
        with pytest.raises(ConfigurationError) as caught:
            manager.execute({"action": action, "expected_revision": inspected["revision"], "edits": [proposed]})
        assert caught.value.code == "invalid_argument"
        assert path.read_text() == original
    saved = manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit(1)]})
    assert "url: !secret database" in path.read_text() and "opaque: {nested: retained}" in path.read_text()
    assert not active.appdaemon.missing_app_warnings
    assert active.storage.url.get_secret_value() == "sqlite+aiosqlite:///synthetic-private.db"
    assert "synthetic-private" not in json.dumps(saved)


def test_unrelated_save_keeps_accepted_zone_alias_and_does_not_materialize_defaults(configuration):
    path, _, _ = configuration
    path.write_text(MAIN.replace("time_zone: UTC", "time_zone: us/eastern"))
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["values"]["appdaemon.time_zone"] == "us/eastern"
    assert inspected["effective_values"]["appdaemon.time_zone"] == "US/Eastern"
    saved = manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit(1)]})
    source = read_config_file(path)
    assert source["appdaemon"]["time_zone"] == "us/eastern"
    assert "app_dir" not in source["appdaemon"] and "cert_verify" not in source["appdaemon"]
    assert "transport" not in source["http"]
    assert saved["changed_fields"] == ["appdaemon.latitude"]


def test_array_references_and_literal_app_directory_survive_unrelated_saves(configuration):
    path, _, _ = configuration
    original = MAIN.replace("  undocumented:", "  app_dir: ./apps\n  import_paths: [safe, !secret import_path]\n  undocumented:")
    (path.parent / "secrets.yaml").write_text("password: synthetic-private-password\nimport_path: synthetic-private-import\n")
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["values"]["appdaemon.app_dir"] == "./apps"
    assert inspected["active_values"]["appdaemon.app_dir"] == str((path.parent / "apps").resolve())
    assert inspected["fields_status"]["appdaemon.import_paths"]["write_only"]
    assert "appdaemon.import_paths" not in inspected["values"]
    assert "appdaemon.import_paths" not in inspected["effective_values"]
    assert "synthetic-private-import" not in json.dumps(inspected)
    manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit(1)]})
    assert "app_dir: ./apps" in path.read_text()
    assert "!secret import_path" in path.read_text()


def test_unknown_runtime_and_arbitrary_write_targets_are_rejected(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    for target in (["appdaemon", "config_file"], ["appdaemon", "undocumented"], ["private_section", "credential"], ["appdaemon", "plugins"]):
        with pytest.raises(ConfigurationError) as caught:
            manager.execute({"action": "save", "expected_revision": revision, "edits": [edit("unsafe", target)]})
        assert caught.value.code == "invalid_argument"
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "inspect", "path": "/tmp/arbitrary-target.yaml"})
    assert path.read_text() == MAIN


def test_component_presence_operations_preserve_nested_settings_and_references(configuration):
    path, _, _ = configuration
    original = MAIN + "admin:\n  stats_update: none\n  private: !secret password\napi: {}\n"
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["values"]["admin"] is True
    assert inspected["effective_values"]["old_admin"] is False
    assert inspected["active_values"]["admin"] is True
    assert "synthetic-" not in json.dumps(inspected)
    kept = manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit({}, ["admin"])]})
    assert path.read_text() == original
    assert not kept["pending"]
    saved = manager.execute(
        {
            "action": "save",
            "expected_revision": kept["revision"],
            "edits": [
                edit({}, ["old_admin"]),
                edit(None, ["api"], "clear"),
            ],
        }
    )
    data = read_config_file(path)
    assert data["old_admin"] == {}
    assert "api" not in data
    assert data["admin"] == {"stats_update": "none", "private": "synthetic-private-password"}
    assert "!secret password" in path.read_text()
    assert saved["pending"]
    assert set(saved["changed_fields"]) == {"old_admin", "api"}


@pytest.mark.parametrize("value", [True, False, None, {"unexpected": "value"}])
def test_component_enable_requires_an_empty_mapping(configuration, value):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "save", "expected_revision": revision, "edits": [edit(value, ["api"])]})
    assert caught.value.code == "invalid_argument"
    assert path.read_text() == MAIN


@pytest.mark.parametrize("section", ["admin: null\n", "admin: !secret admin_section\n"])
def test_present_null_and_reference_components_are_preserved_exactly(configuration, section):
    path, _, _ = configuration
    secret_file = path.parent / "secrets.yaml"
    secret_file.write_text(secret_file.read_text() + "admin_section: {fixture_password: synthetic-nested-password}\n")
    original = MAIN + section
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["values"]["admin"] is True
    assert "synthetic-" not in json.dumps(inspected)
    saved = manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit({}, ["admin"])]})
    assert path.read_text() == original
    assert not saved["pending"]


def test_component_changes_cannot_remove_the_last_http_consumer(configuration):
    path, _, _ = configuration
    original = MAIN + "admin: {}\n"
    path.write_text(original)
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=True)
    revision = manager.execute({"action": "inspect"})["revision"]
    request = {"expected_revision": revision, "edits": [edit(None, ["admin"], "clear")]}
    invalid = manager.execute({"action": "validate", **request})
    assert not invalid["valid"]
    assert invalid["errors"][0]["path"] == ["admin"]
    assert "HTTP consumer" in invalid["errors"][0]["message"]
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "save", **request})
    assert caught.value.code == "validation_failed"
    assert path.read_text() == original
    replacement = manager.execute({"action": "save", **request, "edits": [*request["edits"], edit({}, ["api"])]})
    assert "admin" not in read_config_file(path)
    assert read_config_file(path)["api"] == {}
    assert replacement["pending"]


def test_runtime_and_obsolete_fields_cannot_be_mutated(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    for target in (
        ["appdaemon", "config_dir"],
        ["appdaemon", "config_file"],
        ["appdaemon", "write_toml"],
        ["appdaemon", "ext"],
        ["appdaemon", "stop_function"],
        ["appdaemon", "ad_version"],
        ["appdaemon", "use_dictionary_unpacking"],
        ["hadashboard", "profile_dashboard"],
    ):
        for action in ("set", "clear", "reference"):
            request = edit(True, target, action)
            if action == "reference":
                request.update(reference="env_var", key="ADM08_FLAG")
            with pytest.raises(ConfigurationError) as caught:
                manager.execute({"action": "save", "expected_revision": revision, "edits": [request]})
            assert caught.value.code == "invalid_argument"
    assert path.read_text() == MAIN


def test_component_enable_and_settings_edits_do_not_conflict_with_disable(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    enabled = manager.execute(
        {
            "action": "save",
            "expected_revision": revision,
            "edits": [
                edit({}, ["hadashboard"]),
                edit(True, ["hadashboard", "force_compile"]),
            ],
        }
    )
    assert read_config_file(path)["hadashboard"] == {"force_compile": True}
    original = path.read_text()
    invalid = manager.execute(
        {
            "action": "validate",
            "expected_revision": enabled["revision"],
            "edits": [
                edit(None, ["hadashboard"], "clear"),
                edit(False, ["hadashboard", "force_compile"]),
            ],
        }
    )
    assert not invalid["valid"]
    assert invalid["errors"][0]["code"] == "conflicting_edits"
    assert path.read_text() == original


def test_includes_environment_and_source_context_cleanup(configuration, monkeypatch):
    path, _, _ = configuration
    included = path.with_name("http.yaml")
    included.write_text("password: !secret password\n")
    monkeypatch.setenv("ADM08_TIMEZONE", "UTC")
    path.write_text(MAIN.split("http:")[0].replace("time_zone: UTC", "time_zone: !env_var ADM08_TIMEZONE") + f"http: !include {included}\n")
    active = MainConfig.from_config_file(path)
    manager = ConfigurationManagement(active, explicit_selection=True)
    inspection = manager.execute({"action": "inspect"})
    assert "http.password" not in inspection["values"]
    assert "http.password" not in inspection["active_values"]
    assert not inspection["fields_status"]["http.password"]["editable"]
    assert inspection["fields_status"]["appdaemon.time_zone"]["reference"]["kind"] == "env_var"
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "save", "expected_revision": inspection["revision"], "edits": [edit("value", ["http", "password"])]})
    assert caught.value.code == "unsupported"
    monkeypatch.delenv("ADM08_TIMEZONE")
    with pytest.raises(ConfigurationError):
        manager.execute({"action": "inspect"})
    independent = path.with_name("independent.yaml")
    independent.write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\nhttp: {password: !secret password}\n")
    independent.parent.joinpath("secrets.yaml").unlink()
    with pytest.raises(ConfigReadFailure):
        MainConfig.from_config_file(independent)


def test_retiring_runtime_or_revoked_authorization_cannot_save(configuration):
    path, _, manager = configuration
    revision = manager.execute({"action": "inspect"})["revision"]
    states = iter([True, False])
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "save", "expected_revision": revision, "edits": [edit(9)]}, current=lambda: next(states))
    assert caught.value.code == "unavailable"
    assert path.read_text() == MAIN


@pytest.mark.parametrize(
    "private_url",
    [
        "http://user:private-url-password@127.0.0.1:5152",
        "http://127.0.0.1:5152/?token=private-url-password",
        "http://127.0.0.1:5152/#token=private-url-password",
    ],
)
def test_url_changes_are_pending_and_embedded_credentials_are_withheld(configuration, private_url):
    path, _, _ = configuration
    path.write_text(MAIN.replace("http:\n", "http:\n  url: http://127.0.0.1:5151\n"))
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["active_values"]["http.url"] == "http://127.0.0.1:5151/"
    saved = manager.execute(
        {
            "action": "save",
            "expected_revision": inspected["revision"],
            "edits": [edit("http://127.0.0.1:5152", ["http", "url"])],
        }
    )
    assert saved["pending"]
    saved = manager.execute(
        {
            "action": "save",
            "expected_revision": saved["revision"],
            "edits": [edit(private_url, ["http", "url"])],
        }
    )
    assert "private-url-password" not in json.dumps(saved)
    assert "http.url" not in saved["values"]
    assert "http.url" not in saved["effective_values"]
    assert saved["fields_status"]["http.url"]["write_only"]


@pytest.mark.parametrize("explicit", [False, True])
def test_toml_conversion_preserves_original_references_and_selection(tmp_path, monkeypatch, explicit):
    path = tmp_path / "appdaemon.toml"
    original = '[appdaemon]\nlatitude = 0\nlongitude = 0\nelevation = 0\ntime_zone = "!env ADM08_TIMEZONE"\n[http]\npassword = "!secret password"\n'
    path.write_text(original)
    (tmp_path / "secrets.toml").write_text('password = "synthetic-toml-password"\n')
    monkeypatch.setenv("ADM08_TIMEZONE", "UTC")
    active = MainConfig.from_config_file(path)
    manager = ConfigurationManagement(active, explicit_selection=explicit)
    inspected = manager.execute({"action": "inspect"})
    assert inspected["format"] == "toml"
    assert "synthetic-toml-password" not in json.dumps(inspected)
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "save", "expected_revision": inspected["revision"], "edits": [edit(1)]})
    assert caught.value.code == "unsupported"
    converted = manager.execute({"action": "convert", "expected_revision": inspected["revision"]})
    assert path.read_text() == original
    assert converted["format"] == "yaml" and converted["converted"] and converted["pending"]
    assert converted["startup_selection"] == ("explicit" if explicit else "automatic")
    assert "synthetic-toml-password" not in json.dumps(converted)
    yaml = path.with_suffix(".yaml")
    assert "!secret password" in yaml.read_text() and "!env_var ADM08_TIMEZONE" in yaml.read_text()
    assert MainConfig.from_config_file(yaml).http.password.get_secret_value() == "synthetic-toml-password"


def test_toml_conversion_does_not_replace_conflicting_yaml(tmp_path):
    path = tmp_path / "appdaemon.toml"
    path.write_text("[appdaemon]\nlatitude=0\nlongitude=0\nelevation=0\ntime_zone='UTC'\n")
    target = path.with_suffix(".yaml")
    target.write_text("owner content")
    manager = ConfigurationManagement(MainConfig.from_config_file(path), explicit_selection=False)
    revision = manager.execute({"action": "inspect"})["revision"]
    with pytest.raises(ConfigurationError) as caught:
        manager.execute({"action": "convert", "expected_revision": revision})
    assert caught.value.code == "conflict"
    assert target.read_text() == "owner content"


def test_document_batch_validation_does_not_commit_partial_edits(configuration):
    path, _, _ = configuration
    documents = YamlDocumentManager()
    original = documents.open(path)
    with pytest.raises(YamlDocumentError):
        documents.prepare(
            original,
            [
                (["appdaemon", "latitude"], 1, False),
                (["appdaemon", "longitude"], "invalid", False),
            ],
            expected_revision=original.revision,
        )
    assert path.read_text() == MAIN
