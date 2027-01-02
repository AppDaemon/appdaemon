"""Runtime-owned, administrator-facing saved configuration management."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import ssl
import threading
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

from pydantic import AnyUrl, BaseModel, ConfigDict, Field, SecretBytes, SecretStr, ValidationError
from ruamel.yaml.comments import CommentedMap, TaggedScalar
import tomli

from appdaemon.configuration_metadata import configuration_metadata
from appdaemon.exceptions import ConfigReadFailure, ConfigurationConflict
from appdaemon.logging_preview import LoggingPreviewRequest, logging_preview
from appdaemon.models.config.yaml import MainConfig, process_restart_sections
from appdaemon.models.config.log import RUNTIME_FILTER_TIMEOUT, SYSTEM_LOG_NAME_MAP
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file.discovery import resolve_app_config_files
from appdaemon.utils.file.snapshot import capture_sources, sources_changed
from appdaemon.utils.file.yaml import YamlSecretContext, yaml_secret_context
from appdaemon.utils.file.yaml_document import YamlDocument, YamlDocumentError, YamlDocumentManager


class ConfigurationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ConfigurationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: list[str] = Field(min_length=1, max_length=8)
    action: Literal["set", "clear", "reference", "clone", "reset_system"]
    value: Any = None
    reference: Literal["secret", "env_var"] | None = None
    key: str | None = Field(default=None, max_length=128)
    source: str | None = Field(default=None, max_length=128)
    materialize: bool | None = None


class ConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["metadata", "inspect", "validate", "save", "convert", "preview", "log_references"]
    expected_revision: str | None = Field(default=None, min_length=1, max_length=128)
    edits: list[ConfigurationEdit] = Field(default_factory=list, max_length=256)
    preview: LoggingPreviewRequest | None = None
    log_key: str | None = Field(default=None, max_length=128)


_INTERNAL = {"config_file", "config_dir", "stop_function", "write_toml", "ext", "ad_version"}
_MISSING = object()
_REFERENCE = re.compile(r"^!(secret|env)\s+(\w+)$")


def _json_value(value: Any, *, credentials: bool = False) -> Any:
    if isinstance(value, SecretBytes):
        return value.get_secret_value().hex() if credentials else None
    if isinstance(value, SecretStr):
        return value.get_secret_value() if credentials else None
    if isinstance(value, dict):
        return {str(key): _json_value(item, credentials=credentials) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item, credentials=credentials) for item in value]
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, AnyUrl):
        return str(value)
    if hasattr(value, "zone"):
        return value.zone
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return None


def _lookup(data: Any, path: list[str]) -> tuple[Any, bool]:
    for key in path:
        if isinstance(data, TaggedScalar):
            return _MISSING, True
        if not isinstance(data, dict) or key not in data:
            return _MISSING, False
        data = data[key]
    return data, False


def _reference(value: Any) -> dict[str, str] | None:
    if isinstance(value, TaggedScalar) and str(value.tag) in {"!secret", "!env_var"}:
        return {"kind": str(value.tag)[1:], "key": str(value.value)}
    if isinstance(value, str) and (match := _REFERENCE.fullmatch(value)):
        return {"kind": "secret" if match[1] == "secret" else "env_var", "key": match[2]}
    return None


def _sensitive(value: Any) -> bool:
    if isinstance(value, TaggedScalar):
        return True
    if isinstance(value, dict):
        return any(_sensitive(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_sensitive(item) for item in value)
    if isinstance(value, str) and _REFERENCE.fullmatch(value):
        return True
    if isinstance(value, str) and "://" in value:
        try:
            parsed = urlsplit(value)
            return parsed.username is not None or parsed.password is not None or bool(parsed.query or parsed.fragment)
        except ValueError:
            return True
    return False


class ConfigurationManagement:
    def __init__(
        self, active: MainConfig, *, explicit_selection: bool,
        logging_active: MainConfig | None = None, module_debug_overrides: dict[str, str] | None = None,
        loglevel_override: str | None = None,
    ):
        self._active = active.model_copy(deep=True)
        self._module_debug_overrides = dict(module_debug_overrides or {})
        self._loglevel_override = loglevel_override
        if logging_active is not None:
            self._active.logs = logging_active.logs.model_copy(deep=True)
        self._selected = Path(active.appdaemon.config_file).absolute()
        self._config_dir = Path(active.appdaemon.config_dir).absolute()
        self._path = self._selected
        self._explicit = explicit_selection
        self._documents = YamlDocumentManager(config_dir=active.appdaemon.config_dir)
        self._lock = threading.RLock()
        self._key = secrets.token_bytes(32)
        self._metadata = configuration_metadata(active)
        self._fields = {".".join(field["path"]): field for field in self._metadata["fields"]}
        source = active._source_snapshot.get(self._selected.resolve())
        self._active_source_available = source is not None
        try:
            self._active_source = self._raw(source, self._selected.suffix) if source is not None else {}
        except YamlDocumentError:
            # Runtime parsing remains compatible; unsafe documents cannot be edited.
            self._active_source_available = False
            self._active_source = {}
        if logging_active is not None and self._active_source_available:
            logging_source = logging_active._source_snapshot.get(self._selected.resolve())
            try:
                original = self._raw(logging_source, self._selected.suffix) if logging_source is not None else None
            except YamlDocumentError:
                original = None
            if original is None:
                self._active_source_available = False
            elif "logs" in original:
                self._active_source["logs"] = original["logs"]
            else:
                self._active_source.pop("logs", None)
        self._active_revision = self._identity(self._active)

    def _raw(self, content: bytes, suffix: str) -> dict:
        data = tomli.loads(content.decode("utf-8")) if suffix == ".toml" else self._documents._parse(content)
        if not isinstance(data, dict):
            raise YamlDocumentError("Main configuration must be a mapping")
        return data

    def _semantic_values(self, model: MainConfig) -> dict:
        data = _json_value(model.model_dump(mode="python", by_alias=True), credentials=True)
        if data.get("storage") is None:
            # Both forms use the same default operational database.
            data["storage"] = {"url": None}
        if model.http is not None:
            data["http"]["ssl_enabled"] = model.http.tls_enabled
        for section in ("appdaemon", "hadashboard"):
            if isinstance(data.get(section), dict):
                for key in _INTERNAL | {"dashboard", "profile_dashboard"}:
                    data[section].pop(key, None)
        return data

    def _identity(self, model: MainConfig) -> str:
        data = self._semantic_values(model)
        payload = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        return hmac.new(self._key, payload, hashlib.sha256).hexdigest()

    def _open(self) -> YamlDocument:
        if self._path.suffix == ".toml":
            return self._documents.open_toml(self._path)
        return self._documents.open(self._path)

    def _refresh_log_fields(self, document: YamlDocument) -> None:
        raw = self._raw(document.content, document.path.suffix)
        logs = raw.get("logs") if isinstance(raw, dict) else None
        names = list(self._active.logs.root)
        if isinstance(logs, dict):
            names.extend(name for name in logs if isinstance(name, str) and name not in names)
        self._metadata = configuration_metadata(self._active, names)
        self._fields = {".".join(field["path"]): field for field in self._metadata["fields"]}

    def _model(self, document: YamlDocument) -> MainConfig:
        context = YamlSecretContext(document.path)
        with capture_sources(document.source_snapshot), yaml_secret_context(context):
            config = read_config_file(document.path)
        has_module_debug = isinstance(config, dict) and isinstance(config.get("appdaemon"), dict) and "module_debug" in config["appdaemon"]
        normalized = self._documents._normalize_main_config(config, document.path)
        if not has_module_debug and not self._active._startup_normalized:
            normalized["appdaemon"].pop("module_debug", None)
        if self._module_debug_overrides:
            normalized["appdaemon"].setdefault("module_debug", {}).update(self._module_debug_overrides)
        if self._loglevel_override:
            normalized["appdaemon"]["loglevel"] = self._loglevel_override
        return MainConfig.model_validate(normalized)

    def _candidate_restart_requirements(self, model: MainConfig, paths: list[list[str]]) -> dict[str, list[str]]:
        sections = process_restart_sections(self._active, model)
        active = self._semantic_values(self._active)
        candidate = self._semantic_values(model)
        fields = []
        for path in paths:
            name = ".".join(path)
            owned = (path[0] == "logs" and "logs" in sections) or any(
                name == section or name.startswith(section + ".")
                for section in sections if section != "logs"
            )
            if owned and _lookup(active, path)[0] != _lookup(candidate, path)[0]:
                fields.append(name)
        return {"restart_required_sections": list(sections), "restart_required_fields": fields}

    def _can_omit_system_log(self, raw: dict, key: str) -> bool:
        logs = raw.get("logs")
        if key not in SYSTEM_LOG_NAME_MAP or not isinstance(logs, CommentedMap):
            return False
        log = logs.get(key)
        if not isinstance(log, CommentedMap):
            return False
        editable = {
            field["path"][2] for field in self._metadata["fields"]
            if field["path"][:2] == ["logs", key] and len(field["path"]) == 3
            and field["editable"] and field["path"][2] != "name"
        }
        if not set(log).issubset(editable) or log.merge:
            return False
        if logs.ca.items.get(key) or log.ca.comment or log.ca.items or log.ca.end:
            return False
        if self._documents._shared_aliases(raw, logs) or self._documents._shared_aliases(raw, log):
            return False
        if log.anchor.value:
            return False
        return all(
            isinstance(value, (str, int, float, bool, type(None)))
            and not _sensitive(value)
            and not getattr(getattr(value, "anchor", None), "value", None)
            for value in log.values()
        )

    def _inspect(self, document: YamlDocument) -> dict[str, Any]:
        raw = self._raw(document.content, document.path.suffix)
        model = self._model(document)
        actual = _json_value(self._active.model_dump(mode="python", by_alias=True))
        effective = _json_value(model.model_dump(mode="python", by_alias=True))
        for values, configuration in ((actual, self._active), (effective, model)):
            if configuration.http is not None:
                values["http"]["ssl_enabled"] = configuration.http.tls_enabled
            for name, log in configuration.logs.root.items():
                if "filter_timeout" not in log.model_fields_set:
                    values["logs"][name]["filter_timeout"] = RUNTIME_FILTER_TIMEOUT
        active_semantic = self._semantic_values(self._active)
        saved_semantic = self._semantic_values(model)
        values, active_values, effective_values, statuses = {}, {}, {}, {}
        changed_fields = []
        for name, field in self._fields.items():
            path = field["path"]
            value, blocked = _lookup(raw, path)
            active_source, active_blocked = _lookup(self._active_source, path)
            ref = _reference(value)
            presence = field["control"] == "presence"
            secret = not presence and (field["secret"] or _sensitive(value))
            parent, _ = _lookup(raw, path[:-1])
            shared = parent is not _MISSING and self._documents._shared_aliases(raw, parent)
            editable = bool(field["editable"] and not blocked and not shared and document.path.suffix != ".toml")
            status: dict[str, Any] = {"present": value is not _MISSING, "editable": editable}
            if path == ["http", "ssl_enabled"] and model.http is not None:
                status["automatic_value"] = model.http.ssl_certificate is not None and model.http.ssl_key is not None
                # TLS activation is observable transport state, not reference or certificate content.
                effective_values[name] = model.http.tls_enabled
                if self._active_source_available:
                    active_values[name] = self._active.http is not None and self._active.http.tls_enabled
            if blocked:
                status["inherited"] = True
            if path == ["storage", "url"]:
                status["using_default"] = model.storage is None or model.storage.url is None
            if secret:
                status["write_only"] = True
            if ref is not None:
                status["reference"] = ref
            if blocked:
                status["reason"] = "Field belongs to an included or referenced document"
            elif shared:
                status["reason"] = "Editing a shared YAML alias is not supported"
            elif not field["editable"]:
                status["reason"] = "Not available for managed editing" if field["control"] == "unmanaged" else "Runtime-only or unsupported structured field"
            elif document.path.suffix == ".toml":
                status["reason"] = "Convert explicitly to YAML before editing"
            elif secret and ref is None and not field["secret"]:
                status["reason"] = "Existing credential-bearing value is write-only"
            if presence:
                if value is not _MISSING:
                    values[name] = True
                effective_values[name] = getattr(model, path[0]) is not None
                if self._active_source_available:
                    active_values[name] = getattr(self._active, path[0]) is not None
                saved_value, _ = _lookup(saved_semantic, path)
                prior_value, _ = _lookup(active_semantic, path)
                if saved_value != prior_value:
                    changed_fields.append(name)
                statuses[name] = status
                continue
            if value is not _MISSING and not secret and ref is None and field["editable"]:
                values[name] = _json_value(value)
            effective_value, _ = _lookup(effective, path)
            if effective_value is not _MISSING and field["editable"] and not secret and not blocked and not _sensitive(effective_value):
                effective_values[name] = _json_value(effective_value)
            active_value, _ = _lookup(actual, path)
            if (
                self._active_source_available
                and active_value is not _MISSING
                and field["editable"]
                and not field["secret"]
                and not active_blocked
                and not _sensitive(active_source)
                and not _sensitive(active_value)
            ):
                active_values[name] = _json_value(active_value)
            saved_value, _ = _lookup(saved_semantic, path)
            prior_value, _ = _lookup(active_semantic, path)
            if saved_value != prior_value:
                changed_fields.append(name)
            statuses[name] = status
        identity = self._identity(model)
        restart_sections = process_restart_sections(self._active, model)
        restart_fields = [
            name for name in changed_fields
            if ("logs" in restart_sections and name.startswith("logs."))
            or name in restart_sections
        ]
        if "logs" in restart_sections and not any(name.startswith("logs.") for name in restart_fields):
            restart_fields.append("logs")
        file_info: dict[str, Any] = {
            "path": str(document.path),
            "directory": str(self._config_dir),
            "startup_path": str(self._selected),
        }
        if not self._explicit:
            file_info["competing_files"] = [
                str(path) for name in ("appdaemon.yaml", "appdaemon.toml")
                if (path := self._config_dir / name) != document.path and path.is_file()
            ]
        return {
            "version": 1,
            "format": "toml" if document.path.suffix == ".toml" else "yaml",
            "file_info": file_info,
            "revision": document.revision,
            "active_revision": self._active_revision,
            "pending": identity != self._active_revision or document.path != self._selected,
            "values": values,
            "active_values": active_values,
            "fields_status": statuses,
            "effective_values": effective_values,
            "changed_fields": changed_fields,
            "restart_required_fields": restart_fields,
            "explicit_logs": list(raw["logs"]) if isinstance(raw.get("logs"), dict) else [],
            "reset_omittable_system_logs": [
                key for key in SYSTEM_LOG_NAME_MAP
                if document.path.suffix != ".toml" and self._can_omit_system_log(raw, key)
            ],
            "startup_selection": "explicit" if self._explicit else "automatic",
        }

    def _reference_location(self, source: Path, path: list[str], sources: dict[Path, bytes]) -> str:
        source = source.resolve()
        value = self._raw(sources[source], source.suffix)
        local_path: list[str] = []
        for part in path:
            while isinstance(value, TaggedScalar) and str(value.tag) == "!include":
                source = Path(str(value.value)).resolve()
                if source not in sources:
                    raise YamlDocumentError("Included configuration could not be located")
                value = self._raw(sources[source], source.suffix)
                local_path = []
            if not isinstance(value, dict) or part not in value:
                raise YamlDocumentError("Configured log reference could not be located")
            value = value[part]
            local_path.append(part)
        return f"{source}:{'.'.join(local_path)}"

    def _app_reference_files(self, directory: Path, exclude: set[str]) -> list[Path]:
        files: list[Path] = []
        seen: set[Path] = set()

        def scan(folder: Path) -> None:
            resolved = folder.resolve()
            if resolved in seen or not os.access(folder, os.R_OK | os.X_OK):
                raise YamlDocumentError("App configuration could not be checked for log references")
            seen.add(resolved)
            for item in folder.iterdir():
                if item.name.startswith(".") or item.name in exclude:
                    continue
                if item.is_dir():
                    scan(item)
                elif item.is_file() and item.suffix in {".yaml", ".yml", ".toml"}:
                    if not os.access(item, os.R_OK):
                        raise YamlDocumentError("App configuration could not be checked for log references")
                    files.append(item)

        scan(directory)
        return files

    def _log_references(self, document: YamlDocument, key: str) -> list[dict[str, str]]:
        model = self._model(document)
        references: list[dict[str, str]] = []
        app_dir = model.appdaemon.app_dir
        try:
            exclude = set(model.appdaemon.exclude_dirs or ()) | {"ruff.toml", "pyproject.toml", "secrets.yaml"}
            directory_exists = app_dir.exists()
            files = resolve_app_config_files(
                self._app_reference_files(app_dir, exclude),
            ).selected if directory_exists else ()
            context = YamlSecretContext(main_file=document.path)
            with capture_sources({**document.source_snapshot, document.path.resolve(): document.content}) as sources:
                with yaml_secret_context(context):
                    read_config_file(document.path)
                    for name, plugin in model.appdaemon.plugins.items():
                        if getattr(plugin, "log", None) == key:
                            references.append({
                                "kind": "plugin", "name": name,
                                "location": self._reference_location(
                                    document.path, ["appdaemon", "plugins", name, "log"], sources,
                                ),
                            })
                    for path in files:
                        contents = read_config_file(path)
                        if not isinstance(contents, dict):
                            raise YamlDocumentError("App configuration could not be checked for log references")
                        for name, config in contents.items():
                            if isinstance(config, dict) and config.get("log") == key:
                                references.append({
                                    "kind": "app", "name": str(name),
                                    "location": self._reference_location(path, [str(name), "log"], sources),
                                })
                if sources_changed({path: data for path, data in sources.items() if path != document.path.resolve()}):
                    raise YamlDocumentError("Configuration changed while checking log references")
                if app_dir.exists() != directory_exists or (
                    directory_exists
                    and resolve_app_config_files(self._app_reference_files(app_dir, exclude)).selected != files
                ):
                    raise YamlDocumentError("App configuration changed while checking log references")
        except (ConfigReadFailure, ConfigurationConflict, OSError, TypeError, ValueError):
            raise YamlDocumentError("App configuration could not be checked for log references") from None
        return references

    def execute(self, data: object, *, current: Callable[[], bool] = lambda: True) -> dict:
        try:
            request = ConfigurationRequest.model_validate(data)
            if len(json.dumps(data, allow_nan=False)) > 128 * 1024:
                raise ValueError
        except (ValidationError, TypeError, ValueError):
            raise ConfigurationError("invalid_argument", "Invalid configuration management request") from None
        with self._lock:
            if not current():
                raise ConfigurationError("unavailable", "Configuration runtime or authorization changed")
            try:
                if request.action == "preview":
                    if request.preview is None or request.edits or request.expected_revision is not None or request.log_key is not None:
                        raise ConfigurationError("invalid_argument", "A standalone logging preview is required")
                    return logging_preview(request.preview)
                if request.preview is not None:
                    raise ConfigurationError("invalid_argument", "Preview is not valid for this action")
                document = self._open()
                self._refresh_log_fields(document)
                if request.action == "log_references":
                    if (
                        request.log_key is None or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,127}", request.log_key) is None
                        or request.edits or request.expected_revision is not None
                    ):
                        raise ConfigurationError("invalid_argument", "A standalone custom log key is required")
                    return {"references": self._log_references(document, request.log_key)}
                if request.log_key is not None:
                    raise ConfigurationError("invalid_argument", "Log key is not valid for this action")
                if request.action == "metadata":
                    return deepcopy(self._metadata)
                if request.action == "inspect":
                    return self._inspect(document)
                if request.expected_revision is None or not hmac.compare_digest(document.revision, request.expected_revision):
                    raise ConfigurationError("conflict", "Configuration changed; reload before editing")
                if request.action == "convert":
                    if request.edits:
                        raise ConfigurationError("invalid_argument", "Conversion does not accept edits")
                    return self._convert(document, current)
                if document.path.suffix == ".toml":
                    raise ConfigurationError("unsupported", "Convert explicitly to YAML before editing")
                try:
                    edits = self._edits(document, request.edits)
                    if not edits:
                        if request.action == "validate":
                            return {"valid": True, "errors": [], "changes": [],
                                    **self._candidate_restart_requirements(self._model(document), [])}
                        return {**self._inspect(document), "saved": True}
                    prepared = self._documents.prepare(document, edits, expected_revision=request.expected_revision)
                    for path, _, clear in edits:
                        if len(path) == 2 and path[0] == "logs" and clear and path[1] not in SYSTEM_LOG_NAME_MAP:
                            references = self._log_references(document, path[1])
                            for reference in self._log_references(prepared, path[1]):
                                if reference not in references:
                                    references.append(reference)
                            if references:
                                raise YamlDocumentError(
                                    "The log is referenced by configured apps or plugins",
                                    errors=[{
                                        "path": path, "code": "log_referenced",
                                        "message": f"{item['kind'].capitalize()} {item['name']} references this log at {item['location']}.",
                                    } for item in references],
                                )
                    edited_logs = {path[1] for path, _, _ in edits if len(path) >= 2 and path[0] == "logs"}
                    if edited_logs:
                        candidate_logs = self._model(prepared).logs.root
                        for key in edited_logs:
                            log = candidate_logs.get(key)
                            if (
                                log is not None
                                and "alias" not in (log.model_extra or {})
                                and log.level_prefix is not None
                                and log.filename not in ("STDOUT", "STDERR")
                            ):
                                raise YamlDocumentError(
                                    "Log destination does not support a level prefix",
                                    errors=[{
                                        "path": ["logs", key, "level_prefix"],
                                        "code": "invalid_destination",
                                        "message": "A syslog level prefix is supported only for standard output or standard error.",
                                    }],
                                )
                    if any(path[:2] in (["http", "ssl_enabled"], ["http", "ssl_certificate"], ["http", "ssl_key"]) for path, _, _ in edits):
                        http = self._model(prepared).http
                        if http is not None and http.ssl_enabled is True:
                            try:
                                http.create_ssl_context()
                            except (OSError, ssl.SSLError) as error:
                                raise YamlDocumentError(
                                    "Incoming HTTPS certificate validation failed",
                                    errors=[
                                        {"path": ["http", "ssl_enabled"], "code": "invalid_certificate", "message": "Use matching, readable PEM certificate and private-key files without a password."}
                                    ],
                                ) from error
                except YamlDocumentError as error:
                    if request.action != "validate":
                        raise
                    return {"valid": False, "errors": error.errors or [{"path": [], "code": "validation_failed", "message": str(error)}], "changes": []}
                if request.action == "validate":
                    proposed = self._model(prepared)
                    proposed_http = proposed.http
                    downgrade = self._active.http is not None and self._active.http.tls_enabled and (proposed_http is None or not proposed_http.tls_enabled)
                    return {
                        "valid": True, "errors": [], "changes": [".".join(path) for path, _, _ in edits],
                        **self._candidate_restart_requirements(proposed, [list(path) for path, _, _ in edits]),
                        **({"tls_downgrade": True} if downgrade else {}),
                    }
                if not current():
                    raise ConfigurationError("unavailable", "Configuration runtime or authorization changed")
                saved = self._documents.save_prepared(document, prepared)
                return {**self._inspect(saved), "saved": True}
            except YamlDocumentError as error:
                text = str(error)
                conflict = any(word in text.lower() for word in ("stale", "changed", "already exists"))
                code = "unavailable" if "durability" in text else "conflict" if conflict else "validation_failed"
                raise ConfigurationError(code, text) from None
            except (OSError, ValueError, TypeError, ValidationError):
                raise ConfigurationError("unavailable", "Configuration could not be inspected or saved") from None

    def _edits(self, document: YamlDocument, edits: list[ConfigurationEdit]) -> list:
        raw = self._raw(document.content, document.path.suffix)
        new_log_names = []
        for edit in edits:
            if len(edit.path) >= 2 and edit.path[0] == "logs":
                log_name = edit.path[1]
                if log_name not in SYSTEM_LOG_NAME_MAP:
                    new_log_names.append(log_name)
        if new_log_names:
            known_log_names = [
                field["path"][1]
                for field in self._metadata["fields"]
                if len(field["path"]) == 3 and field["path"][0] == "logs"
            ]
            self._metadata = configuration_metadata(self._active, [*known_log_names, *new_log_names])
            self._fields = {".".join(field["path"]): field for field in self._metadata["fields"]}
        result, seen, reset_paths = [], set(), set()
        for edit in edits:
            name = ".".join(edit.path)
            field = self._fields.get(name)
            if edit.action != "clone" and (edit.source is not None or edit.materialize is not None):
                raise ConfigurationError("invalid_argument", "Source is valid only when duplicating a log")
            if len(edit.path) == 2 and edit.path[0] == "logs":
                log_name = edit.path[1]
                if log_name in SYSTEM_LOG_NAME_MAP:
                    if edit.action != "reset_system":
                        raise ConfigurationError("invalid_argument", "Built-in log definitions cannot be removed")
                    if (name in seen or edit.value is not None or edit.reference is not None or edit.key is not None
                            or not self._can_omit_system_log(raw, log_name)
                            or any(path[:2] == edit.path for path, _, _ in result)):
                        raise ConfigurationError("unsupported", "The system log cannot safely be restored to an implicit definition")
                    seen.add(name)
                    reset_paths.add(tuple(edit.path))
                    result.append((edit.path, None, True))
                    continue
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,127}", log_name):
                    raise ConfigurationError("invalid_argument", "Invalid custom log key")
                if name in seen:
                    raise ConfigurationError("invalid_argument", "Duplicate log definition edit")
                seen.add(name)
                if edit.action == "clear":
                    value, blocked = _lookup(raw, edit.path)
                    if blocked:
                        raise ConfigurationError("unsupported", "Edit the included source document externally")
                    if value is not _MISSING:
                        result.append((edit.path, None, True))
                    continue
                if edit.action == "set" and edit.value == {}:
                    value, blocked = _lookup(raw, edit.path)
                    if blocked:
                        raise ConfigurationError("unsupported", "Edit the included source document externally")
                    if value is not _MISSING:
                        raise ConfigurationError("conflict", "The target log already exists")
                    result.append((edit.path, {}, False))
                    continue
                if edit.action == "clone":
                    source = edit.source
                    if (
                        source is None or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,127}", source) is None
                        or source == log_name or edit.value is not None or edit.reference is not None or edit.key is not None
                    ):
                        raise ConfigurationError("invalid_argument", "A valid source log is required")
                    existing, blocked = _lookup(raw, edit.path)
                    if blocked or existing is not _MISSING:
                        raise ConfigurationError("conflict", "The target log already exists or is inherited")
                    source_path = ["logs", source]
                    original, blocked = _lookup(raw, source_path)
                    prior = [(path, value, clear) for path, value, clear in result if path[:2] == source_path]
                    root_edit = next(((value, clear) for path, value, clear in reversed(prior) if len(path) == 2), None)
                    if root_edit:
                        raise ConfigurationError("invalid_argument", "Save the source log before duplicating it")
                    if original is _MISSING and source in ("access_log", "diag_log", "audit") and not edit.materialize:
                        original, blocked = _lookup(raw, ["logs", "main_log"])
                    if original is _MISSING and source in SYSTEM_LOG_NAME_MAP:
                        original = {"filename": "STDERR"} if source == "error_log" else {}
                    if blocked or not isinstance(original, dict):
                        raise ConfigurationError("unsupported", "The source log cannot be duplicated safely")
                    clone = deepcopy(original)
                    result.append((edit.path, clone, False))
                    continue
                raise ConfigurationError("invalid_argument", "A custom log definition is created with an empty mapping")
            if edit.action in {"clone", "reset_system"}:
                raise ConfigurationError("invalid_argument", "Only custom log definitions can be duplicated")
            if field is None or field["path"] != edit.path or not field["editable"] or name in seen:
                raise ConfigurationError("invalid_argument", "Field is not safely editable")
            seen.add(name)
            value, blocked = _lookup(raw, edit.path)
            if blocked:
                raise ConfigurationError("unsupported", "Edit the included source document externally")
            if field["control"] == "presence":
                if edit.action not in {"set", "clear"} or (edit.action == "set" and edit.value != {}):
                    raise ConfigurationError("invalid_argument", "Enable a component with an empty mapping or disable it by removing its key")
                if edit.action == "set" and value is not _MISSING:
                    continue
                if edit.action == "clear" and value is _MISSING:
                    continue
            if edit.action == "reference":
                if edit.reference is None or edit.key is None or re.fullmatch(r"\w{1,128}", edit.key) is None:
                    raise ConfigurationError("invalid_argument", "A valid reference kind and key are required")
                replacement = TaggedScalar(value=edit.key, tag="!" + edit.reference)
            elif edit.action == "clear":
                if field["required"] and not field["nullable"]:
                    raise ConfigurationError("invalid_argument", "A required field cannot be cleared")
                if value is _MISSING:
                    created = next(
                        (candidate for path, candidate, clear in reversed(result)
                         if path == edit.path[:2] and not clear and isinstance(candidate, dict)),
                        None,
                    )
                    if created is None or edit.path[-1] not in created:
                        continue
                replacement = None
            else:
                replacement = edit.value
                if isinstance(replacement, (dict, list)) and field["type"] != "array" and field["control"] != "presence":
                    raise ConfigurationError("invalid_argument", "A scalar field requires a scalar value")
                if isinstance(replacement, list) and any(not isinstance(item, (str, int, float, bool)) for item in replacement):
                    raise ConfigurationError("invalid_argument", "Only scalar list entries can be edited")
            result.append((edit.path, replacement, edit.action == "clear"))
        components = {name for name, field in self._fields.items() if field["control"] == "presence"}
        for path, _, clear in result:
            if len(path) == 2 and path[0] == "logs" and clear and any(
                len(candidate) > 2 and candidate[:2] == path
                and (tuple(path) not in reset_paths or child_clear)
                for candidate, _, child_clear in result
            ):
                message = "Undo edits to the log before removing its definition."
                raise YamlDocumentError(message, errors=[{"path": path, "code": "conflicting_edits", "message": message}])
        component_edits = [(path, clear) for path, _, clear in result if len(path) == 1 and path[0] in components]
        for path, clear in component_edits:
            if clear and any(len(candidate) > 1 and candidate[0] == path[0] for candidate, _, _ in result):
                message = "Undo edits to component settings before disabling the component."
                raise YamlDocumentError(message, errors=[{"path": path, "code": "conflicting_edits", "message": message}])
        if component_edits and "http" in raw:
            enabled = set(raw) & components
            for path, clear in component_edits:
                if clear:
                    enabled.discard(path[0])
                else:
                    enabled.add(path[0])
            if not enabled:
                message = "Keep at least one HTTP consumer (AUI, Old admin, API or HADashboard) enabled to retain management access."
                raise YamlDocumentError(message, errors=[{"path": path, "code": "management_access", "message": message} for path, clear in component_edits if clear])
        return result

    def _convert(self, document: YamlDocument, current: Callable[[], bool]) -> dict:
        if document.path.suffix != ".toml":
            raise ConfigurationError("unsupported", "Only TOML configuration can be converted")
        raw = self._raw(document.content, ".toml")

        def references(value: Any) -> Any:
            if isinstance(value, dict):
                return CommentedMap({key: references(item) for key, item in value.items()})
            if isinstance(value, list):
                return [references(item) for item in value]
            if (ref := _reference(value)) is not None:
                return TaggedScalar(value=ref["key"], tag="!" + ref["kind"])
            return value

        converted = references(raw)
        if not isinstance(converted, CommentedMap):
            raise ConfigurationError("validation_failed", "TOML configuration must be a mapping")
        # Retain the TOML secret source rather than copying resolved credentials.
        secret_path = Path(raw["secrets"]) if "secrets" in raw else document.path.with_name("secrets.toml")
        if secret_path.exists():
            converted["secrets"] = str(secret_path)
        content = self._documents._serialize(converted)
        target = document.path.with_suffix(".yaml")
        sources = self._documents._validate(target, content, False)
        candidate = YamlDocument(target, document.revision, content, source_snapshot=sources)
        if self._identity(self._model(candidate)) != self._identity(self._model(document)):
            raise ConfigurationError("validation_failed", "YAML conversion would change configuration semantics")
        if not current():
            raise ConfigurationError("unavailable", "Configuration runtime or authorization changed")
        saved = self._documents.create_yaml(document, content)
        self._path = saved.path
        return {
            **self._inspect(saved),
            "converted": True,
            "conversion_notice": (
                "Original TOML retained. Explicit configuration-file selection is unchanged; select the YAML file yourself at startup."
                if self._explicit
                else "Original TOML retained. YAML takes precedence at startup when using automatic configuration discovery."
            ),
        }
