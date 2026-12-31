"""Read-only application inventory and unresolved configuration inspection."""

import asyncio
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from appdaemon.exceptions import ConfigReadFailure
from appdaemon.models.config import AppConfig
from appdaemon.models.internal.app_management import ManagedObject
from appdaemon.stream.adstream import MutationError
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file.yaml import _YamlReference

_TOML_REFERENCE = re.compile(r"^!(?:secret|env)\s+\w+$")


def _reference(value: Any) -> bool:
    return isinstance(value, _YamlReference) or (type(value) is str and _TOML_REFERENCE.match(value) is not None)


def _json_value(value: Any, ancestors: set[int] | None = None) -> Any:
    if _reference(value):
        return str(value)
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    ancestors = set() if ancestors is None else ancestors
    if id(value) in ancestors:
        raise ValueError("recursive configuration")
    ancestors.add(id(value))
    try:
        if isinstance(value, list):
            return [_json_value(item, ancestors) for item in value]
        if isinstance(value, dict) and all(type(key) is str for key in value):
            return {key: _json_value(item, ancestors) for key, item in value.items()}
        raise ValueError("unsupported configuration value")
    finally:
        ancestors.remove(id(value))


def _loaded_comparison(configured: Any, loaded: Any) -> tuple[bool, bool]:
    """Return whether a known difference or an unresolved reference exists."""
    if _reference(configured):
        return False, True
    if isinstance(configured, dict) and isinstance(loaded, dict):
        different = configured.keys() != loaded.keys()
        unknown = False
        for key in configured.keys() & loaded.keys():
            left, right = configured[key], loaded[key]
            if key == "dependencies" and isinstance(right, set):
                left = {left} if type(left) is str else set(left) if isinstance(left, list) and all(type(v) is str for v in left) else left
            changed, unresolved = _loaded_comparison(left, right)
            different |= changed
            unknown |= unresolved
        return different, unknown
    if isinstance(configured, list) and isinstance(loaded, list):
        different = len(configured) != len(loaded)
        unknown = False
        for left, right in zip(configured, loaded):
            changed, unresolved = _loaded_comparison(left, right)
            different |= changed
            unknown |= unresolved
        return different, unknown
    return configured != loaded, False


def _read_files(paths: set[Path], logger) -> dict[Path, dict | None]:
    files = {}
    for path in paths:
        try:
            files[path] = read_config_file(path, resolve_references=False)
        except ConfigReadFailure as error:
            logger.warning("Unable to read unresolved application configuration: %s", type(error).__name__)
            files[path] = None
    return files


def _path(value: Path | None, base: Path, *, relative_to: Path | None = None) -> dict[str, str] | None:
    if value is None:
        return None
    absolute = (value if value.is_absolute() else (relative_to or base) / value).resolve()
    try:
        display = str(absolute.relative_to(base.resolve()))
    except ValueError:
        display = str(absolute)
    return {"full": str(absolute), "display": display}


def _plain_string(value: Any) -> str | None:
    return value if type(value) is str and not _reference(value) else None


def _dependencies(raw: dict | None) -> list[str] | None:
    if raw is None:
        return None
    value = raw.get("dependencies", [])
    if _plain_string(value) is not None:
        return [value]
    if isinstance(value, list) and all(_plain_string(item) is not None for item in value):
        return value
    return None


def _lifecycle_busy(manager, app_name: str) -> bool:
    lock = getattr(manager, "_app_transition_locks", {}).get(app_name)
    if app_name in getattr(manager, "_scanner_reserved_apps", set()):
        return True
    if lock is not None and lock.locked():
        return True
    return any(
        operation.target == app_name and operation.status in {"pending", "running"}
        for operation in getattr(manager, "lifecycle_operations", ())
    )


@dataclass
class _LegacyIdentityCache:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    signature: tuple = ()
    expires: float = 0
    identities: dict[str, dict[str, str]] = field(default_factory=dict)


async def legacy_app_identities(ad) -> dict[str, dict[str, str]]:
    """Project literal module/class names without using resolved app arguments."""
    if not ad.apps_enabled:
        return {}
    manager = ad.app_management
    cache = getattr(ad, "_legacy_app_identity_cache", None)
    if not isinstance(cache, _LegacyIdentityCache):
        cache = _LegacyIdentityCache()
        ad._legacy_app_identity_cache = cache
    async with cache.lock:
        known_files = manager.dependency_manager.app_config_files
        configs = {name: cfg for name, cfg in manager.app_config.root.items() if isinstance(cfg, AppConfig) and cfg.config_path in known_files}
        signature = tuple((name, id(cfg), cfg.config_path) for name, cfg in configs.items())
        now = asyncio.get_running_loop().time()
        if cache.signature == signature and now < cache.expires:
            return cache.identities
        files = await ad.run_in_executor(_read_files, {cfg.config_path for cfg in configs.values() if cfg.config_path}, manager.logger)
        identities: dict[str, dict[str, str]] = {}
        ambiguous: set[str] = set()
        for name, cfg in configs.items():
            if manager.app_config.root.get(name) is not cfg or cfg.config_path not in manager.dependency_manager.app_config_files:
                continue
            file = files.get(cfg.config_path)
            raw = file.get(name) if isinstance(file, dict) else None
            if not isinstance(raw, dict):
                continue
            identity = {key: value for key in ("class", "module") if (value := _plain_string(raw.get(key))) is not None}
            entity_ids = {name if "." in name else f"app.{name}", f"app.{name}"}
            for entity_id in entity_ids:
                if entity_id in identities:
                    ambiguous.add(entity_id)
                else:
                    identities[entity_id] = identity
        for entity_id in ambiguous:
            identities.pop(entity_id, None)
        cache.signature = signature
        cache.expires = now + 5
        cache.identities = identities
        return identities


async def safe_legacy_app_identities(ad) -> dict[str, dict[str, str]]:
    try:
        return await legacy_app_identities(ad)
    except Exception as error:
        logging.getLogger("AppDaemon._stream").warning("Application identity projection unavailable: %s", type(error).__name__)
        return {}


async def inventory(ad) -> list[dict[str, Any]]:
    if not ad.apps_enabled:
        return []
    manager = ad.app_management
    configs = {name: cfg for name, cfg in manager.app_config.root.items() if isinstance(cfg, AppConfig)}
    files = await ad.run_in_executor(_read_files, {cfg.config_path for cfg in configs.values() if cfg.config_path}, manager.logger)
    result = []
    for name, cfg in configs.items():
        if manager.app_config.root.get(name) is not cfg:
            continue
        file = files.get(cfg.config_path)
        raw = file.get(name) if isinstance(file, dict) else None
        raw = raw if isinstance(raw, dict) else None
        disabled = raw.get("disable", False) if raw is not None else None
        if type(disabled) is not bool:
            disabled = None
        managed = manager.objects.get(name)
        if not isinstance(managed, ManagedObject) or managed.type != "app":
            managed = None
        result.append(
            {
                "name": name,
                "module": _plain_string(raw.get("module")) if raw else None,
                "class": _plain_string(raw.get("class")) if raw else None,
                "config_revision": cfg._lifecycle_revision,
                "disabled": disabled,
                "generation": managed.id if managed else None,
                "running": managed.running if managed else None,
                "lifecycle_busy": _lifecycle_busy(manager, name) or bool(managed and managed.retiring),
                "manually_stopped": managed.manually_stopped if managed else None,
                "dependency_status": manager.get_app_dependency_status(name),
                "pin_app": managed.pin_app if managed else None,
                "pin_thread": managed.pin_thread if managed else None,
                "dependencies": _dependencies(raw),
                "source_path": _path(managed.module_path, ad.config_dir, relative_to=ad.app_dir.parent) if managed else None,
                "config_path": _path(cfg.config_path, ad.config_dir),
            }
        )
    return result


async def configuration(ad, data: object) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"app"} or not isinstance(data["app"], str):
        raise MutationError("invalid_argument", "An application name is required.")
    if not ad.apps_enabled:
        raise MutationError("not_found", "Application configuration is unavailable.")
    manager = ad.app_management
    name = data["app"]
    cfg = manager.app_config.root.get(name)
    if not isinstance(cfg, AppConfig) or cfg.config_path is None:
        raise MutationError("not_found", "Application configuration is unavailable.")
    files = await ad.run_in_executor(_read_files, {cfg.config_path}, manager.logger)
    if manager.app_config.root.get(name) is not cfg:
        raise MutationError("stale", "Application configuration changed; retry.")
    file = files[cfg.config_path]
    if not isinstance(file, dict) or name not in file:
        raise MutationError("unavailable", "Unresolved application configuration is unavailable.")
    raw = file[name]
    try:
        safe = _json_value(raw)
    except ValueError:
        raise MutationError("unavailable", "Application configuration contains unsupported values.") from None
    comparison = "unavailable"
    managed = manager.objects.get(name)
    if isinstance(managed, ManagedObject) and managed.type == "app" and managed.running:
        loaded = getattr(managed.object, "config_model", None)
        if isinstance(loaded, AppConfig):
            loaded_values = loaded.model_dump(mode="python", by_alias=True, exclude_unset=True, exclude={"name", "config_path"})
            different, unknown = _loaded_comparison(raw, loaded_values)
            comparison = "different" if different else "unknown" if unknown else "matches"
    return {"configuration": safe, "loaded_comparison": comparison}
