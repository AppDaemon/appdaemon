"""Versioned, conservative metadata for the core configuration editor.

``conditions`` entries of kind ``value_relation`` apply to the containing
field when every ``when`` predicate holds. ``path`` names the other operand.
They describe model validation, not visibility or unconditional constraints.
"""

import json
from datetime import timedelta
from typing import get_args

from pydantic import BaseModel
from pydantic.json_schema import GenerateJsonSchema
from pytz import all_timezones
from pytz.tzinfo import BaseTzInfo

from appdaemon.models.config.log import RUNTIME_FILTER_TIMEOUT, SYSTEM_LOG_NAME_MAP, AppDaemonLogConfig
from appdaemon.models.config.yaml import MainConfig


class _ConfigurationSchema(GenerateJsonSchema):
    """Describe the two runtime-only schema types Pydantic cannot represent."""

    def is_instance_schema(self, schema):
        if schema["cls"] is BaseTzInfo:
            return {"type": "string"}
        return super().is_instance_schema(schema)

    def callable_schema(self, schema):
        return {}


_INTERNAL = {("appdaemon", name) for name in ("config_dir", "config_file", "write_toml", "ext", "ad_version", "stop_function", "use_dictionary_unpacking")} | {
    ("hadashboard", name) for name in ("config_dir", "config_file", "dashboard", "profile_dashboard")
}
_MANAGED_EXCLUDED = {
    ("storage", "url"),
    ("appdaemon", "missing_app_warnings"),
    ("appdaemon", "api_ssl_certificate"),
    ("appdaemon", "api_ssl_key"),
    ("appdaemon", "api_port"),
    ("appdaemon", "api_key"),
    ("appdaemon", "use_stream"),
    ("appdaemon", "invalid_config_warnings"),
    ("appdaemon", "threads"),
}
_HTTPS = {("http", name) for name in ("ssl_enabled", "ssl_certificate", "ssl_key")} | {("appdaemon", "cert_verify")}

_BASIC = {("appdaemon", name) for name in ("latitude", "longitude", "elevation", "time_zone", "app_dir", "loglevel", "disable_apps", "production_mode", "cert_verify")} | {
    ("http", "url"),
    ("http", "password"),
    ("auth", "mode"),
}

_COMPONENTS = {
    "admin": ("Enable AUI", "Enable the legacy AUI interface."),
    "old_admin": ("Enable Old admin", "Enable the older Admin interface."),
    "api": ("Enable API", "Enable the REST API."),
    "hadashboard": ("Enable HADashboard", "Enable the legacy HADashboard interface."),
}

_DESCRIPTIONS = {
    "latitude": "Latitude of the installation in degrees.",
    "longitude": "Longitude of the installation in degrees.",
    "elevation": "Elevation of the installation in meters.",
    "time_zone": "IANA time zone used for scheduling.",
    "app_dir": "Directory containing apps, relative to the configuration directory unless absolute.",
    "plugins": "Plugin configurations, managed separately from core settings.",
    "extensions": "Extension configurations, managed separately from core settings.",
    "config_dir": "Configuration directory supplied by AppDaemon.",
    "config_file": "Configuration file supplied by AppDaemon.",
    "write_toml": "Runtime flag selecting TOML output.",
    "ext": "Configuration file extension selected at runtime.",
    "ad_version": "Running AppDaemon version.",
    "stop_function": "Runtime shutdown callback.",
    "loglevel": "Minimum log level for AppDaemon.",
    "log_size": "Maximum log file size before rotation, in bytes.",
    "log_generations": "Number of rotated log generations to retain.",
    "filename": "Log output destination or file path.",
    "format": "Format string for log records.",
    "date_format": "Date and time format for log records.",
    "output_format": "Format of log output.",
    "transport": "Transport used by the HTTP event stream.",
    "trusted_proxies": "Proxy addresses or networks trusted for forwarded requests.",
    "password": "Password for legacy HTTP authentication.",
    "api_key": "API authentication key.",
    "url": "Connection URL for this service.",
    "mode": "Authentication mode.",
    "allow_legacy_password": "Allow legacy password authentication in managed mode.",
    "session_idle_timeout": "Idle session timeout in seconds.",
    "session_max_lifetime": "Maximum session lifetime in seconds.",
    "session_retention": "Retention period for session records in seconds.",
    "min_length": "Minimum accepted password length.",
    "max_length": "Maximum accepted password length.",
    "reject_common_passwords": "Reject passwords found in the common-password list.",
    "total_threads": "Number of dedicated worker threads; unset enables automatic management.",
    "pin_apps": "Pin each app to a dedicated worker thread.",
    "pin_threads": "Number of worker threads reserved for pinned apps.",
    "threadpool_workers": "Number of workers in the internal thread pool.",
    "production_mode": "Disable automatic app update checks.",
    "disable_apps": "Disable loading and running apps.",
    "cert_verify": "Legacy outgoing verification preference exposed through AppDaemon.cert_verify; Core plugin clients use their own TLS configuration.",
    "ssl_certificate": "PEM file containing the server certificate and any intermediate certificate chain. Inbound TLS requires both this file and the private key.",
    "ssl_key": "PEM file containing the server private key. Inbound TLS requires both this file and the server certificate.",
    "plugin_performance_update": "Interval in seconds between plugin performance updates.",
    "internal_function_timeout": "Maximum time an app thread waits for an internal async call.",
    "exclude_dirs": "Directory names excluded from app discovery, in addition to the built-in exclusions.",
    "discard_init_events": "Discard events that arrive while an app is initializing.",
    "utility_delay": "Interval between utility loop iterations.",
    "admin_delay": "Interval between callback/queue statistics collection and runtime activity publication.",
    "stats_update": "Enable or disable periodic runtime statistics collection.",
    "check_app_updates_profile": "Profile application update checks; reports are logged when the real-time utility loop exceeds its scheduling skew threshold.",
    "missing_app_warnings": "Compatibility option; current Core reports missing modules independently of this flag.",
    "invalid_config_warnings": "Compatibility option; current Core reports invalid app configuration independently of this flag.",
    "use_stream": "Legacy option; not required for managed Stream connections.",
    "qsize_warning_threshold": "Total queued callbacks above which starvation warnings are considered.",
    "qsize_warning_step": "Queue checks between repeated starvation warnings.",
    "qsize_warning_iterations": "Queue checks above the threshold before starvation warnings.",
    "max_utility_skew": "Maximum tolerated utility loop scheduling skew.",
    "managed_stream_max_connections": "Simultaneous WebSocket clients, including browser tabs and external clients, in managed authentication modes.",
    "managed_stream_handshake_timeout": "Seconds allowed for a new WebSocket client to complete its authentication hello.",
    "managed_stream_max_outbound_bytes": "Maximum UTF-8 bytes in one serialized outbound message, not the total queued bytes.",
    "ssl_enabled": "Enable incoming HTTPS; automatic when omitted or null, based on certificate and private-key settings.",
    "enabled": "Enable the password policy.",
    "filters": "Filters applied to app source files.",
    "namespaces": "Named namespace configurations.",
    "import_paths": "Additional paths used to import app modules.",
    "starttime": "Simulated start time for AppDaemon.",
    "endtime": "Simulated end time for AppDaemon.",
    "timewarp": "Rate at which simulated time advances.",
    "dashboard": "Runtime flag indicating that the dashboard is enabled.",
    "profile_dashboard": "Runtime flag selecting dashboard profiling.",
    "log_thread_actions": "Log callback worker-thread activity for diagnosing application execution.",
    "suppress_log_messages": "Suppress informational HASS service-result messages; errors remain logged.",
    "import_method": "Application import-path discovery mode; default and expert currently share the same discovery path.",
    "ascii_encode": "Replace non-ASCII characters in application log messages.",
    "load_distribution": "Choose unpinned callback workers by queue load, random choice or round-robin.",
    "thread_duration_warning_threshold": "Callback execution duration in seconds above which warnings are emitted; zero disables them.",
    "dashboard_dir": "Directory containing HADashboard definitions.",
    "force_compile": "Recompile HADashboard on every page request instead of using cached output.",
    "compile_on_start": "Recompile HADashboard on its first request after startup.",
    "level": "Minimum severity emitted by this logger.",
    "filter_threshold": "Repeated-message count that starts duplicate suppression; zero disables filtering.",
    "filter_timeout": "Initial duplicate-message grace period, in seconds.",
    "filter_repeat_delay": "Seconds between repeated-message summary notices.",
    "level_prefix": "Optional syslog severity prefix for STDOUT or STDERR output.",
}

_HELP = {
    "api": (
        "Enable the built-in REST service, event, state and log routes on the shared HTTP listener. It does not gate the /stream API, "
        "managed authentication routes or application-owned endpoints. The api mapping has no schema-defined editable child options; "
        "existing manual entries are preserved."
    ),
    "url": (
        "The shared listener serves browser interfaces, REST and /stream. Core reads its host and explicit port, defaulting to port 80"
        " when omitted regardless of scheme. It does not use URL path/query components as a routing prefix. Keep the complete source "
        "URL for compatibility. TLS activation is controlled separately; reverse-proxy TLS termination does not require AppDaemon TLS."
    ),
    "transport": (
        "Managed authentication requires WebSocket. Shared-password modes support WebSocket, Socket.IO or SockJS; only one "
        "transport is active. AUI and HADashboard use the configured transport; modern Admin and current "
        "SDK/adctl clients use WebSocket. Compatibility password clients may share the managed WebSocket endpoint when allowed."
    ),
    "managed_stream_max_connections": (
        "Counts connected WebSocket clients, including connections still waiting for hello. Each Admin browser tab, legacy UI page or "
        "external client can consume one connection. Increase for more concurrent clients, not more subscriptions in an existing "
        "connection. New connections receive HTTP 503 when the limit is reached. These limits apply only in managed authentication "
        "modes."
    ),
    "managed_stream_handshake_timeout": (
        "Starts when the WebSocket connection is created and ends when authentication hello succeeds. Slow or unauthenticated clients "
        "are disconnected when this many seconds elapse. Increase only for clients that cannot complete their initial handshake in "
        "time; this is not a session lifetime or idle timeout."
    ),
    "managed_stream_max_outbound_bytes": (
        "Limits each serialized UTF-8 outbound response or event, before sending, in managed authentication modes. Increase when "
        "legitimate large state/event responses exceed the limit, accounting for memory use. Oversized messages invalidate the client."
        " This is not a total outbound queue limit: the separate pending-event delivery cap is fixed at 128 tasks."
    ),
    "ssl_enabled": (
        "Omitted or null preserves certificate-based activation. True requires matching readable PEM certificate/private-key files; "
        "false retains those settings but disables incoming TLS. The URL scheme does not activate TLS. A reverse proxy may terminate "
        "HTTPS while AppDaemon serves HTTP. Disabling is a security downgrade and requires confirmation. Changing listener/TLS "
        "settings may disconnect this client; saved changes are not applied automatically."
    ),
    "ssl_certificate": (
        "PEM server certificate followed by any intermediate chain. Incoming HTTPS needs a matching private key. Enabling validates "
        "that both files can be loaded, without checking browser trust, hostname or expiry. Password-protected keys are unsupported "
        "for explicit enablement. No files are uploaded, inspected or generated here."
    ),
    "ssl_key": (
        "Matching PEM private-key file, never its contents. Incoming HTTPS requires a server certificate too. Disabling HTTPS "
        "preserves both paths and references. File readability and PEM pairing are checked for explicit enablement; the runtime "
        "remains authoritative."
    ),
    "cert_verify": (
        "Legacy AppDaemon.cert_verify compatibility preference for application/third-party consumers. Current Core plugin clients do "
        "not consume this global flag: HASS uses its plugin cert_verify/cert_path and MQTT uses its own TLS settings. It does not "
        "configure incoming HTTPS."
    ),
    "mode": (
        "Authentication governs HTTP and stream clients. Omitted configuration uses legacy shared-password authentication; "
        "legacy_shared is an alias with the same behavior. Without an HTTP password legacy access can be anonymous. "
        "Managed users, sessions and tokens are recommended for new installations; managed_legacy is an alias for managed, "
        "not automatic password compatibility. Both require WebSocket and a provisioned interactive administrator. "
        "AUI/HADashboard compatibility requires a configured HTTP password and explicit allow_legacy_password."
    ),
    "allow_legacy_password": (
        "Allows shared-password clients through supported managed-authentication compatibility paths. These clients do not have "
        "per-user capabilities; managed-only operations still require managed credentials. Configure a nonempty HTTP password "
        "before enabling it. Use temporarily for older clients such as AUI and HADashboard, then disable after migration."
    ),
    "session_idle_timeout": (
        "Idle expiry for managed browser sessions, in seconds; zero disables idle expiry. Authenticated activity renews the idle "
        "deadline, but not the maximum lifetime. Increase only when legitimately inactive sessions need to remain connected."
    ),
    "session_max_lifetime": (
        "Absolute managed-session lifetime in seconds, regardless of activity; zero disables this limit. Expiry requires signing in again. This is separate from token expiry and stream hello timeout."
    ),
    "session_retention": "Seconds retained before obsolete managed-session records are purged. This controls operational history cleanup, not how long an active session may authenticate.",
    "enabled": "Password-policy enablement controls password validation during provisioning and password changes. It does not turn authentication off or reset existing passwords.",
    "min_length": (
        "Minimum password characters enforced when passwords are created or changed. Must be at least one and no greater than maximum length; existing passwords are not retroactively replaced."
    ),
    "max_length": "Maximum password characters accepted at provisioning or password changes. Must be at least the minimum; this does not change existing password hashes.",
    "reject_common_passwords": "Reject known common passwords during provisioning and password changes. Keep enabled unless an explicitly reviewed compatibility need requires otherwise.",
    "app_dir": (
        "Core resolves relative values against the configuration directory. The editable value remains the source spelling; the "
        "default is a hint, not a stored setting. Use this when applications live outside the usual apps directory; inspect resolved "
        "paths in field details."
    ),
    "time_zone": (
        "Scheduling uses Core's installed pytz identifiers, including accepted IANA aliases. Search/select a identifier without "
        "inferring the browser's locale; existing source aliases remain unchanged until selected explicitly."
    ),
    "import_paths": (
        "Ordered additional module search directories. Core adds supported existing directories to Python's import search path after "
        "application discovery. Preserve entry order; use for shared modules outside the application tree."
    ),
    "import_method": (
        "Default, expert and an omitted value share package/module-aware directory discovery. Legacy adds non-package application "
        "directories recursively. Change only for a verified import compatibility issue."
    ),
    "total_threads": (
        "Dedicated callback worker count. An omitted value enables automatic management, normally one worker per pinned app or ten "
        "when pinning is off. Explicit values disable automatic growth; keep enough capacity for pinned and unpinned apps."
    ),
    "pin_apps": (
        "Assign each app to a dedicated callback worker to avoid concurrent callbacks touching the same instance. Disabling pinning "
        "requires application code that safely tolerates concurrent execution."
    ),
    "pin_threads": "Reserves workers numbered zero through count-minus-one for pinned callbacks. Other workers serve unpinned callbacks; it cannot exceed total_threads.",
    "load_distribution": (
        "For unpinned callbacks, load chooses the smallest queue, random picks an unreserved worker, and roundrobin cycles through unreserved workers. This does not move pinned applications."
    ),
    "threadpool_workers": (
        "Capacity of the internal executor used for blocking functions, separate from dedicated callback workers. Increase only when measured executor contention justifies the additional threads."
    ),
    "thread_duration_warning_threshold": (
        "Warns about executing and completed callbacks exceeding the duration in seconds. Zero disables these warnings; it does not cancel callbacks or forcibly terminate threads."
    ),
    "utility_delay": ("Seconds between utility iterations, including app/configuration update checks and runtime housekeeping. Increasing reduces polling frequency but delays detection of changes."),
    "max_utility_skew": (
        "Real-time utility-loop duration threshold in seconds for diagnostic warnings and cumulative profiling reports. This does not cap application execution or alter simulated time."
    ),
    "check_app_updates_profile": (
        "Collect cumulative cProfile data for application update checks. The report is logged when real-time utility-loop duration "
        "exceeds max_utility_skew. Enable temporarily for investigation; profiling adds overhead."
    ),
    "admin_delay": "Statistics sampling/publication interval in seconds for callback and queue activity. It is not a delay before application initialization or a browser refresh setting.",
    "starttime": "Initial scheduler time for Time Travel simulations; command-line overrides take precedence. Omitted uses real time. Use only when replaying/testing time-dependent apps.",
    "endtime": "Simulation stop time; command-line overrides take precedence. This can end the runtime once simulated time reaches the configured boundary.",
    "timewarp": "Simulated seconds advanced per real-time second; one is real-time speed. Command-line overrides take precedence. This changes scheduling time, not managed authentication expiry.",
    "filter_threshold": (
        "Duplicate logging filter starts suppressing repeated messages after the threshold during its initial grace period. Zero "
        "disables filtering. Repeated summaries use filter_repeat_delay; unrelated messages remain visible."
    ),
    "filter_timeout": "Initial grace period in seconds used by the duplicate-message filter. Repeats outside that initial period are not accumulated into a new suppression run.",
    "filter_repeat_delay": "Seconds between summary notices while duplicate suppression is active. Lower values produce more repeated-message notices.",
    "level_prefix": "Adds a syslog severity prefix before formatted records, for STDOUT/STDERR collectors. It is not supported for file destinations.",
}

_CONSTRAINTS = {
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
}


def _model_type(annotation):
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in get_args(annotation):
        model = _model_type(arg)
        if model is not None:
            return model
    return None


def _resolve(schema, definitions):
    if "$ref" in schema:
        return {**definitions[schema["$ref"].rsplit("/", 1)[-1]], **{k: v for k, v in schema.items() if k != "$ref"}}
    return schema


def _variants(schema, definitions):
    schema = _resolve(schema, definitions)
    variants = [_resolve(item, definitions) for item in schema.get("anyOf", [schema])]
    return [item for item in variants if item.get("type") != "null"], any(item.get("type") == "null" for item in variants)


def _group(path):
    if path in _HTTPS:
        return "https"
    root = path[0]
    if root == "appdaemon":
        name = path[-1]
        if name in {"latitude", "longitude", "elevation", "time_zone"}:
            return "general"
        if name in {"plugins"}:
            return "extensions"
        if name in {"loglevel", "module_debug", "ascii_encode", "suppress_log_messages", "log_thread_actions"}:
            return "logging"
        if name.startswith("api_"):
            return "http"
        return "general" if path in _BASIC or name in {"uvloop", "use_dictionary_unpacking"} else "runtime"
    return {
        "auth": "auth",
        "http": "http",
        "storage": "general",
        "extensions": "extensions",
        "logs": "logging",
        "log": "logging",
        "hadashboard": "dashboard",
    }.get(root, "other")


def _json_value(value):
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError):
        return None


def _documentation_url(path: tuple[str, ...]) -> str:
    section = {
        "appdaemon": "appdaemon",
        "auth": "authentication-modes",
        "http": "configuring-the-http-component",
        "api": "configuring-the-http-component",
        "logs": "logs",
        "admin": "configuring-the-admin-interface",
        "hadashboard": "configuring-the-dashboard",
    }.get(path[0], "managed-configuration-editor")
    if path == ("appdaemon", "cert_verify"):
        section = "managed-configuration-editor"
    elif path[0] == "http" and path[-1].startswith("managed_stream_"):
        section = "managed-stream-resource-limits"
    return "/docs/CONFIGURE.html#" + section


def _leaf(path, field, schema, definitions):
    variants, nullable = _variants(schema, definitions)
    types = {item.get("type", "unknown") for item in variants}
    type_ = next(iter(types)) if len(types) == 1 else "unknown"
    if type_ not in {"string", "number", "integer", "boolean", "array", "object"}:
        type_ = "unknown"
    if isinstance(field.default, timedelta):
        type_ = "number"

    secret = any(item.get("writeOnly") or item.get("format") == "password" for item in variants)
    secret = bool(secret or path == ("http", "headers"))
    choices = []
    for item in variants:
        if "enum" in item:
            choices.extend(item["enum"])
        elif "const" in item:
            choices.append(item["const"])
        else:
            choices = []
            break
    constraints = {}
    if len(variants) == 1:
        constraints = {key: value for key, value in variants[0].items() if key in _CONSTRAINTS}

    array_simple = False
    if type_ == "array" and len(variants) == 1:
        items, nullable_item = _variants(variants[0].get("items", {}), definitions)
        item_types = {item.get("type") for item in items}
        array_simple = not nullable_item and len(item_types) == 1 and item_types <= {"string", "integer", "number", "boolean"}
        if array_simple:
            secret = secret or any(item.get("writeOnly") or item.get("format") == "password" for item in items)
            item_schema = {"type": next(iter(item_types))}
            if len(items) == 1:
                item_schema.update({key: value for key, value in items[0].items() if key in _CONSTRAINTS | {"enum", "format"}})
                if "const" in items[0]:
                    item_schema["enum"] = [items[0]["const"]]
            constraints["items"] = item_schema
    editable = path not in _INTERNAL | _MANAGED_EXCLUDED and type_ not in {"object", "unknown"} and (type_ != "array" or array_simple)
    if path == ("appdaemon", "time_zone"):
        choices = list(all_timezones)
    if path == ("appdaemon", "ad_version"):
        # version.py reads the installed distribution metadata at import time.
        default_kind = "environment"
    elif len(path) == 3 and path[0] == "logs" and path[1] in SYSTEM_LOG_NAME_MAP and path[2] == "name":
        default_kind = "computed"
    elif field.is_required():
        default_kind = "none"
    elif field.default_factory is not None:
        default_kind = "computed"
    elif field.default is None:
        default_kind = "none"
    else:
        default_kind = "static"

    label = path[-1].replace("_", " ").capitalize()
    description = field.description or _DESCRIPTIONS.get(path[-1], "")
    if path == ("storage", "url"):
        label = "Database connection"
        description = "SQLite database for managed authentication and operational data."
    elif path == ("http", "url"):
        label = "Listener URL"
        description = "Shared listener host and port for browser interfaces, REST and stream access; TLS is configured separately."
    elif path == ("appdaemon", "uvloop"):
        description = "Use uvloop for the process event loop. Changing this requires a process restart, not a runtime reload."
    if len(path) == 3 and path[0] == "logs" and path[2] == "name":
        description = "Logger name; defaults to the system log name when not supplied."
    if isinstance(field.default, timedelta) and "second" not in description.lower():
        description = f"{description} Value in seconds.".strip()
    control = (
        "password"
        if secret and type_ == "string"
        else "select"
        if choices
        else {"boolean": "checkbox", "number": "number", "integer": "number", "array": "array", "object": "object", "unknown": "unknown"}.get(type_, "text")
    )
    result = {
        "path": list(path),
        "label": label,
        "label_key": "configuration." + ".".join(path),
        "description": description,
        "help": _HELP.get(path[-1], description),
        "documentation_url": _documentation_url(path),
        "group": _group(path),
        "type": type_,
        "control": "unmanaged" if path in _MANAGED_EXCLUDED else "runtime" if path in _INTERNAL else "time_zone" if path == ("appdaemon", "time_zone") else control,
        "required": field.is_required() and path not in _INTERNAL,
        "advanced": path not in _BASIC and not field.is_required(),
        "editable": editable,
        "secret": secret,
        "default_kind": default_kind,
        "nullable": nullable,
    }
    if default_kind == "static" and not secret:
        # Logging consumes a legacy runtime default rather than the model default for unset values.
        value = RUNTIME_FILTER_TIMEOUT if len(path) == 3 and path[0] == "logs" and path[2] == "filter_timeout" else (
            field.default.total_seconds() if isinstance(field.default, timedelta) else schema.get("default")
        )
        # A schema may omit a non-serializable default. Do not invent one.
        if value is not None and (safe := _json_value(value)) is not None:
            result["default"] = safe
    if choices:
        result["enum"] = choices
    if constraints:
        result["constraints"] = constraints
    if path == ("appdaemon", "pin_threads"):
        result["conditions"] = [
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
    return result


def configuration_metadata(active=None, custom_log_names=None) -> dict:
    """Return version 1 metadata derived from the runtime configuration models."""
    schema = MainConfig.model_json_schema(schema_generator=_ConfigurationSchema, by_alias=True)
    definitions = schema["$defs"]
    fields = []

    def visit(model, model_schema, path=()):
        model_schema = _resolve(model_schema, definitions)
        for name, field in model.model_fields.items():
            alias = field.alias or name
            child_path = (*path, alias)
            child_schema = model_schema["properties"][alias]
            if not path and alias in _COMPONENTS:
                label, description = _COMPONENTS[alias]
                fields.append(
                    {
                        "path": [alias],
                        "label": label,
                        "label_key": "configuration." + alias,
                        "description": description,
                        "group": "dashboard" if alias == "hadashboard" else "http" if alias == "api" else "general",
                        "help": _HELP.get(alias, description),
                        "documentation_url": _documentation_url((alias,)),
                        "type": "boolean",
                        "control": "presence",
                        "required": False,
                        "advanced": False,
                        "editable": True,
                        "secret": False,
                        "default_kind": "static",
                        "default": False,
                        "nullable": False,
                    }
                )
                if alias != "hadashboard":
                    continue
            if child_path == ("logs",):
                names = list(SYSTEM_LOG_NAME_MAP)
                if active is not None:
                    names.extend(
                        name
                        for name in active.logs.root
                        if name not in SYSTEM_LOG_NAME_MAP
                    )
                if custom_log_names:
                    names.extend(name for name in custom_log_names if name not in names)
                for log_name in names:
                    visit(AppDaemonLogConfig, definitions["AppDaemonLogConfig"], ("logs", log_name))
                continue
            child_model = _model_type(field.annotation)
            variants, _ = _variants(child_schema, definitions)
            if child_model and not child_model.__pydantic_root_model__ and len(variants) == 1 and "properties" in variants[0]:
                visit(child_model, variants[0], child_path)
            else:
                fields.append(_leaf(child_path, field, child_schema, definitions))

    visit(MainConfig, schema)
    return {"version": 1, "fields": fields}
