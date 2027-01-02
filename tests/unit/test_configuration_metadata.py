import json
from collections.abc import Callable

import pytest
from appdaemon.configuration_metadata import _ConfigurationSchema, configuration_metadata
from appdaemon.models.config.appdaemon import AppDaemonConfig
from appdaemon.models.config.log import AppDaemonFullLogConfig
from appdaemon.models.config.yaml import MainConfig
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.errors import PydanticInvalidForJsonSchema
from pytz.tzinfo import BaseTzInfo

pytestmark = [pytest.mark.unit, pytest.mark.ci]


@pytest.fixture
def fields():
    metadata = configuration_metadata()
    assert metadata["version"] == 1
    assert set(metadata) == {"version", "fields"}
    json.dumps(metadata, allow_nan=False)
    result = {tuple(field["path"]): field for field in metadata["fields"]}
    assert len(result) == len(metadata["fields"])
    return result


def test_contract_and_model_leaf_paths(fields):
    required_keys = {
        "path",
        "label",
        "label_key",
        "description",
        "group",
        "type",
        "control",
        "required",
        "advanced",
        "editable",
        "secret",
        "default_kind",
        "nullable",
    }
    for path, field in fields.items():
        assert required_keys <= field.keys()
        assert set(field) <= required_keys | {"default", "enum", "constraints", "conditions", "help", "documentation_url"}
        assert all(isinstance(part, str) and part for part in path)
        assert field["label"] and isinstance(field["description"], str)
        assert field["label_key"] == "configuration." + ".".join(path)
        assert field["group"] in {
            "general",
            "location",
            "runtime",
            "logging",
            "http",
            "https",
            "auth",
            "storage",
            "extensions",
            "dashboard",
            "other",
        }
        assert field["type"] in {"string", "number", "integer", "boolean", "array", "object", "unknown"}
        assert field["default_kind"] in {"static", "computed", "environment", "none"}
        if "default" in field:
            assert field["default_kind"] == "static" and not field["secret"]

    assert fields["appdaemon", "latitude"]["required"]
    assert fields["appdaemon", "latitude"]["type"] == "number"
    assert fields["appdaemon", "time_zone"]["type"] == "string"
    assert fields["auth", "password_policy", "min_length"]["default"] == 15
    assert fields["logs", "main_log", "log_size"]["default"] == 1000000
    assert fields["logs", "main_log", "format"]["editable"]
    assert ("logs", "main_log", "format_") not in fields
    assert fields["http", "transport"]["enum"] == ["ws", "socketio", "sockjs"]
    assert fields["http", "url"]["nullable"]
    assert not fields["http", "transport"]["nullable"]


def test_only_pydantic_constraints_are_advertised(fields):
    assert fields["http", "managed_stream_max_connections"]["constraints"] == {"minimum": 1}
    assert fields["http", "managed_stream_handshake_timeout"]["constraints"] == {"exclusiveMinimum": 0}
    # These are enforced by Python validators, not Pydantic Field constraints.
    assert "constraints" not in fields["auth", "password_policy", "min_length"]
    assert "constraints" not in fields["auth", "session_idle_timeout"]
    # The log filename union accepts arbitrary paths, not just its literal branch.
    assert "enum" not in fields["logs", "main_log", "filename"]


def test_log_time_hints_do_not_repeat_units(fields):
    for name in ("filter_timeout", "filter_repeat_delay"):
        description = fields["logs", "main_log", name]["description"]
        assert description.lower().count("seconds") == 1


def test_help_links_target_relevant_packaged_documentation(fields):
    assert fields["auth", "mode"]["documentation_url"] == "/docs/CONFIGURE.html#authentication-modes"
    assert fields["http", "ssl_enabled"]["documentation_url"] == "/docs/CONFIGURE.html#configuring-the-http-component"
    assert fields["http", "managed_stream_max_connections"]["documentation_url"] == "/docs/CONFIGURE.html#managed-stream-resource-limits"
    assert fields["logs", "main_log", "filename"]["documentation_url"] == "/docs/CONFIGURE.html#logs"
    assert all(field["documentation_url"].startswith("/docs/CONFIGURE.html#") for field in fields.values())


def test_time_zone_choices_match_the_runtime_validator_and_keep_aliases(fields, tmp_path):
    import pytz

    field = fields["appdaemon", "time_zone"]
    assert field["control"] == "time_zone"
    assert field["enum"] == list(pytz.all_timezones)
    assert "US/Eastern" in field["enum"]
    settings = {"latitude": 0, "longitude": 0, "elevation": 0, "config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml"}
    for name in field["enum"]:
        config = AppDaemonConfig(**settings, time_zone=name)
        assert config.time_zone.zone == name
    assert AppDaemonConfig(**settings, time_zone="us/eastern").time_zone.zone == "US/Eastern"


def test_https_group_contains_only_supported_listener_and_legacy_outgoing_settings(fields):
    assert {path for path, field in fields.items() if field["group"] == "https"} == {
        ("http", "ssl_enabled"),
        ("http", "ssl_certificate"),
        ("http", "ssl_key"),
        ("appdaemon", "cert_verify"),
    }
    assert fields["http", "url"]["group"] == "http"
    assert fields["api",]["group"] == "http"
    for path in (
        ("storage", "url"),
        *(("appdaemon", name) for name in ("missing_app_warnings", "api_ssl_certificate", "api_ssl_key", "api_port", "api_key", "threads", "use_stream", "invalid_config_warnings")),
    ):
        assert not fields[path]["editable"] and fields[path]["control"] == "unmanaged"


def test_arrays_advertise_authoritative_element_shapes_without_enabling_complex_arrays(fields):
    from typing import Literal

    from appdaemon.configuration_metadata import _leaf
    from pydantic import Field, SecretStr

    for name in ("import_paths", "exclude_dirs"):
        assert fields["appdaemon", name]["constraints"]["items"]["type"] == "string"

    class Arrays(BaseModel):
        flags: list[bool] = Field(default_factory=list)
        modes: list[Literal["first", "second"]] = Field(default_factory=list)
        nested: list[list[str]] = Field(default_factory=list)
        optional_items: list[str | None] = Field(default_factory=list)
        credentials: list[SecretStr] = Field(default_factory=list)

    schema = Arrays.model_json_schema()
    metadata = {name: _leaf(("appdaemon", name), field, schema["properties"][name], schema.get("$defs", {})) for name, field in Arrays.model_fields.items()}
    assert metadata["flags"]["constraints"]["items"]["type"] == "boolean"
    assert metadata["modes"]["constraints"]["items"]["enum"] == ["first", "second"]
    assert not metadata["nested"]["editable"] and not metadata["optional_items"]["editable"]
    assert metadata["credentials"]["secret"]


def test_runtime_fields_and_open_mappings_are_not_editable(fields):
    for name in ("config_dir", "config_file", "write_toml", "ext", "ad_version", "stop_function"):
        assert not fields["appdaemon", name]["editable"]
    for name in ("config_dir", "config_file", "dashboard", "profile_dashboard"):
        assert not fields["hadashboard", name]["editable"]
    for name in ("config_dir", "config_file"):
        assert not fields["appdaemon", name]["required"]
        assert fields["appdaemon", name]["control"] == "runtime"
        assert fields["appdaemon", name]["default_kind"] == "none"
    for path in (
        ("appdaemon", "plugins"),
        ("extensions",),
        ("appdaemon", "namespaces"),
        ("appdaemon", "module_debug"),
        ("http", "headers"),
        ("http", "static_dirs"),
        ("log",),
        ("appdaemon", "filters"),
    ):
        assert not fields[path]["editable"]
    assert not any(path[:2] == ("appdaemon", "plugins") and len(path) > 2 for path in fields)
    assert not any(path[0] == "extensions" and len(path) > 1 for path in fields)
    assert fields["logs", "error_log", "log_size"]["editable"]
    assert ("logs", "arbitrary_log", "log_size") not in fields


def test_mandatory_persistent_settings_and_component_presence(fields):
    required = {path for path, field in fields.items() if field["required"]}
    assert required == {("appdaemon", name) for name in ("latitude", "longitude", "elevation", "time_zone")}
    assert all(not fields[path]["advanced"] and fields[path]["group"] == "general" for path in required)
    for component in ("admin", "old_admin", "api", "hadashboard"):
        field = fields[component,]
        assert field["type"] == "boolean" and field["control"] == "presence"
        assert field["editable"] and not field["advanced"] and not field["nullable"]
    assert fields["storage", "url"]["group"] == "general"
    assert fields["storage", "url"]["secret"]
    assert "authentication" in fields["storage", "url"]["description"]
    assert not fields["appdaemon", "use_dictionary_unpacking"]["editable"]


def test_system_log_names_are_computed_but_configurable(fields):
    field = fields["logs", "main_log", "name"]
    assert field["editable"] and field["default_kind"] == "computed"
    assert "default" not in field
    assert AppDaemonFullLogConfig.model_validate({"main_log": {}}).root["main_log"].name == "AppDaemon"
    assert AppDaemonFullLogConfig.model_validate({"main_log": {"name": "Custom"}}).root["main_log"].name == "Custom"
    assert AppDaemonFullLogConfig.model_validate({"custom_log": {"name": "Custom"}}).root["custom_log"].name == "Custom"


def test_existing_custom_log_metadata_is_discovered():
    metadata = configuration_metadata(custom_log_names=["existing_log"])
    fields = {
        tuple(field["path"]): field
        for field in metadata["fields"]
    }
    assert ("logs", "existing_log", "name") in fields
    assert fields[("logs", "existing_log", "filename")]["editable"]


def test_existing_log_keys_and_names_remain_compatible():
    logs = AppDaemonFullLogConfig.model_validate(
        {"legacy log": {"name": "Shared"}, "another.log": {"name": "Shared"}}
    )
    assert set(logs.root) == {"legacy log", "another.log"}


def test_pin_thread_relation_is_conditional_on_both_values(fields):
    field = fields["appdaemon", "pin_threads"]
    assert "constraints" not in field
    assert field["conditions"] == [
        {
            "kind": "value_relation",
            "when": [
                {"path": ["appdaemon", "pin_threads"], "operator": "not_null"},
                {"path": ["appdaemon", "total_threads"], "operator": "not_null"},
            ],
            "operator": "less_than_or_equal",
            "path": ["appdaemon", "total_threads"],
        }
    ]
    base = {"latitude": 0, "longitude": 0, "elevation": 0, "time_zone": "UTC", "config_dir": ".", "config_file": "appdaemon.yaml"}
    AppDaemonConfig.model_validate({**base, "pin_threads": 2})
    AppDaemonConfig.model_validate({**base, "total_threads": 1})
    AppDaemonConfig.model_validate({**base, "pin_threads": 1, "total_threads": 1})
    with pytest.raises(ValidationError):
        AppDaemonConfig.model_validate({**base, "pin_threads": 2, "total_threads": 1})


def test_secrets_and_default_factories_never_expose_values(monkeypatch, fields):
    for path in (("appdaemon", "api_key"), ("http", "password"), ("storage", "url"), ("http", "headers")):
        assert fields[path]["secret"]
        assert "default" not in fields[path]
    assert fields["appdaemon", "exclude_dirs"]["default_kind"] == "computed"
    assert fields["appdaemon", "utility_delay"]["default"] == 1
    assert fields["appdaemon", "utility_delay"]["type"] == "number"
    assert {path for path, field in fields.items() if field["default_kind"] == "environment"} == {("appdaemon", "ad_version")}
    assert "default" not in fields["appdaemon", "ad_version"]

    def forbidden_factory():
        raise AssertionError("metadata must not invoke a runtime default factory")

    monkeypatch.setattr(MainConfig.model_fields["extensions"], "default_factory", forbidden_factory)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "synthetic-token-never-exposed")
    assert "synthetic-token-never-exposed" not in json.dumps(configuration_metadata())


def test_schema_adapter_targets_timezone_and_callable_only():
    class Supported(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        zone: BaseTzInfo
        callback: Callable | None = None

    schema = Supported.model_json_schema(schema_generator=_ConfigurationSchema)
    assert schema["properties"]["zone"]["type"] == "string"
    assert schema["properties"]["callback"]["anyOf"] == [{}, {"type": "null"}]

    class Unsupported:
        pass

    class Other(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        value: Unsupported

    with pytest.raises(PydanticInvalidForJsonSchema):
        Other.model_json_schema(schema_generator=_ConfigurationSchema)
