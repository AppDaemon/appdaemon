"""Extension inspection and restart-required, persisted enablement intent."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import tempfile
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from yaml.nodes import MappingNode, Node, ScalarNode

from appdaemon.authorization import ADMINISTRATOR, AuthenticationRequired, authorize
from appdaemon.extensions import ConfigurationContribution, ExtensionRecord
from appdaemon.stream.adstream import MutationError
from appdaemon.stream.app_inspection import _plain_string
from appdaemon.utils.file.yaml import _RoundTripLoader

if TYPE_CHECKING:
    from appdaemon.appdaemon import AppDaemon
    from appdaemon.stream.adstream import RequestHandler

_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_REVISION = re.compile(r"[0-9a-f]{64}")


def _entries(mapping: MappingNode) -> dict[str, tuple[ScalarNode, Node]]:
    result: dict[str, tuple[ScalarNode, Node]] = {}
    for key, value in mapping.value:
        if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str" or key.value in result:
            raise MutationError("unavailable", "Configuration keys must have unambiguous literal provenance.")
        result[key.value] = (key, value)
    return result


def _insert_mapping(text: str, node: MappingNode, entry: str, newline: str) -> str:
    if node.flow_style:
        if text[node.start_mark.index] != "{":
            raise MutationError("unavailable", "Referenced configuration cannot be edited here.")
        position = node.start_mark.index + 1
        return text[:position] + entry + (", " if node.value else "") + text[position:]
    if not node.value:
        raise MutationError("unavailable", "Configuration mapping provenance is unavailable.")
    position = text.rfind("\n", 0, node.value[0][0].start_mark.index) + 1
    indent = " " * node.value[0][0].start_mark.column
    return text[:position] + indent + entry + newline + text[position:]


def _change_enabled(text: str, extension_id: str, enabled: bool) -> str:
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(root, MappingNode) or root.flow_style:
        raise MutationError("unavailable", "A block YAML main configuration is required.")
    entries = _entries(root)
    newline = "\r\n" if "\r\n" in text else "\n"
    value = "true" if enabled else "false"
    if "extensions" not in entries:
        return _insert_mapping(text, root, f"extensions:{newline}  {extension_id}:{newline}    enabled: {value}", newline)
    key, extensions = entries["extensions"]
    if (
        not isinstance(extensions, MappingNode)
        or extensions.tag != "tag:yaml.org,2002:map"
        or extensions.start_mark.index < key.end_mark.index
        or "&" in text[key.end_mark.index : extensions.start_mark.index + 1]
    ):
        raise MutationError("unavailable", "Referenced extension configuration cannot be edited here.")
    extension_entries = _entries(extensions)
    if extension_id not in extension_entries:
        return _insert_mapping(text, extensions, f"{extension_id}: {{enabled: {value}}}", newline)
    extension_key, settings = extension_entries[extension_id]
    if (
        not isinstance(settings, MappingNode)
        or settings.tag != "tag:yaml.org,2002:map"
        or settings.start_mark.index < extension_key.end_mark.index
        or "&" in text[extension_key.end_mark.index : settings.start_mark.index + 1]
    ):
        raise MutationError("unavailable", "Referenced extension settings cannot be edited here.")
    fields = _entries(settings)
    if "enabled" not in fields:
        return _insert_mapping(text, settings, f"enabled: {value}", newline)
    enabled_key, flag = fields["enabled"]
    if (
        not isinstance(flag, ScalarNode)
        or flag.tag != "tag:yaml.org,2002:bool"
        or flag.start_mark.index < enabled_key.end_mark.index
        or "&" in text[enabled_key.end_mark.index : flag.start_mark.index]
        or text[flag.start_mark.index : flag.end_mark.index].lower() not in {"true", "false", "yes", "no", "on", "off"}
    ):
        raise MutationError("unavailable", "Enablement must be an unreferenced YAML boolean.")
    return text[: flag.start_mark.index] + value + text[flag.end_mark.index :]


def _configuration(ad: AppDaemon) -> tuple[dict[str, Any] | None, str | None, str | None]:
    path = Path(ad.config_file)
    try:
        if not path.is_file():
            raise ValueError("The main configuration is not a regular file")
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        config = tomllib.loads(text) if path.suffix.lower() == ".toml" else yaml.load(text, Loader=_RoundTripLoader)
        extensions = config.get("extensions", {}) if isinstance(config, dict) else None
        if not isinstance(extensions, dict):
            raise ValueError("Extension configuration provenance is unavailable")
        return extensions, hashlib.sha256(raw).hexdigest(), text
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        ad.extensions.logger.warning("Extension configuration inspection is unavailable")
        return None, None, None


def _records(ad: AppDaemon) -> dict[str, ExtensionRecord]:
    return {**ad.extensions.records, **{record.id: record for record in ad.extensions.discovery_failures.values()}}


def _open_path(ad: AppDaemon, record: ExtensionRecord, capabilities: frozenset[str]) -> str | None:
    manifest = record.manifest
    if record.status != "active" or manifest is None or manifest.web is None:
        return None
    if manifest.navigation:
        return next((item["path"] for item in ad.extensions.ui_navigation(capabilities) if item["id"].startswith(f"{record.id}:")), None)
    return manifest.web.path + "/" if ad.extensions._safe_navigation_path(manifest.web.path, absolute=True) else None


async def inventory(ad: AppDaemon, capabilities: frozenset[str]) -> dict[str, Any]:
    configured, revision, text = await ad.run_in_executor(_configuration, ad)
    records = _records(ad)
    names = records.keys() | ({name for name in configured if _plain_string(name) is not None} if configured is not None else ad.extensions.extension_config.keys())
    result = []
    for name in sorted(names):
        record = records.get(name)
        settings = configured.get(name, {}) if configured is not None else None
        enabled = settings.get("enabled", False) if isinstance(settings, dict) else None
        enabled = enabled if type(enabled) is bool else None
        startup = ad.extensions.extension_config.get(name)
        startup_enabled = startup.enabled if startup is not None else False
        mutable = False
        if text is not None and enabled is not None and _ID.fullmatch(name) and Path(ad.config_file).suffix.lower() in {".yaml", ".yml"} and not Path(ad.config_file).is_symlink():
            try:
                _change_enabled(text, name, enabled)
                mutable = True
            except MutationError:
                pass
        result.append(
            {
                "id": name,
                "name": (_plain_string(record.name) or name) if record else name,
                "version": _plain_string(record.version) if record else None,
                "distribution": _plain_string(record.distribution) if record else None,
                "status": record.status if record else "not_discovered",
                "discovered": record is not None,
                "configured_enabled": enabled,
                "startup_enabled": startup_enabled,
                "restart_required": enabled != startup_enabled if enabled is not None else None,
                "mutable": mutable,
                "diagnostic": record.diagnostic if record else "ExtensionNotDiscovered",
                "open_path": _open_path(ad, record, capabilities) if record else None,
            }
        )
    return {"extensions": result, "config_revision": revision, "configuration_available": configured is not None}


def _public_url(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or any(ord(ch) < 32 for ch in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            return None
        return urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    except ValueError:
        return None


def details(ad: AppDaemon, data: object, capabilities: frozenset[str]) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"extension"} or not isinstance(data["extension"], str):
        raise MutationError("invalid_argument", "An extension identifier is required.")
    record = _records(ad).get(data["extension"])
    if record is None:
        raise MutationError("not_found", "The discovered extension is unavailable.")
    manifest = record.manifest
    distribution = record.entry_point.dist if record.entry_point is not None else None
    metadata = distribution.metadata if distribution is not None else {}
    links = []
    if manifest is not None:
        links.extend({"label": label, "url": url} for label in ("documentation", "homepage", "repository", "issues") if (url := _public_url(manifest.metadata.get(label))) is not None)
    if (homepage := _public_url(metadata.get("Home-page"))) is not None:
        links.append({"label": "homepage", "url": homepage})
    if distribution is not None:
        for project in metadata.get_all("Project-URL", []) if hasattr(metadata, "get_all") else []:
            label, separator, value = project.partition(",")
            if separator and (url := _public_url(value.strip())) is not None:
                links.append({"label": _plain_string(label.strip()) or "project", "url": url})
    dependencies = []
    for raw in distribution.requires or [] if distribution is not None else []:
        try:
            requirement = Requirement(raw)
        except InvalidRequirement:
            ad.extensions.logger.warning("Invalid extension distribution dependency metadata")
            continue
        dependencies.append({"name": requirement.name, "specifier": str(requirement.specifier)})
    navigation = []
    configuration = []
    if manifest is not None:
        navigation = [{"id": item.id, "label": item.label, "path": item.path, "capabilities": sorted(item.capabilities)} for item in manifest.navigation if item.capabilities <= capabilities]

        def contributions(items: tuple[ConfigurationContribution, ...]) -> list[dict[str, Any]]:
            result = []
            for item in items:
                if item.capabilities <= capabilities:
                    result.append(
                        {
                            "id": f"{record.id}:{item.id}",
                            "label": item.label,
                            "path": item.path,
                            "capabilities": sorted(item.capabilities),
                            "children": contributions(item.children),
                        }
                    )
            return result

        configuration = contributions(manifest.configuration)
    storage = None
    if _ID.fullmatch(record.id):
        directory = ad.storage.storage_dir / "extensions" / record.id
        if not directory.is_symlink() and not directory.parent.is_symlink():
            storage = {"path": str(directory), "exists": directory.is_dir()}
    return {
        "id": record.id,
        "description": _plain_string(manifest.description) if manifest else _plain_string(metadata.get("Summary")),
        "author": (_plain_string(manifest.metadata.get("author")) if manifest else None) or _plain_string(metadata.get("Author")),
        "license": (_plain_string(manifest.metadata.get("license")) if manifest else None) or _plain_string(metadata.get("License-Expression")) or _plain_string(metadata.get("License")),
        "distribution": _plain_string(record.distribution),
        "installed_version": _plain_string(distribution.version) if distribution is not None else None,
        "compatible_appdaemon": _plain_string(manifest.compatible_appdaemon) if manifest else None,
        "diagnostic": record.diagnostic,
        "links": links,
        "python_dependencies": dependencies,
        "extension_dependencies": None,
        "storage": storage,
        "navigation": navigation,
        "configuration": configuration,
        "registered_capabilities": None,
        "routes": [{"method": method, "path": path} for (method, path), owner in sorted(ad.extensions.committed_routes.items()) if owner == record.id],
    }


def _persist(ad: AppDaemon, extension_id: str, enabled: bool, revision: str) -> dict[str, Any]:
    path = Path(ad.config_file)
    if path.is_symlink() or path.suffix.lower() not in {".yaml", ".yml"}:
        raise MutationError("unavailable", "Enablement editing requires an unreferenced YAML main configuration.")
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise MutationError("unavailable", "A regular main configuration file is required.")
    original = path.read_bytes()
    if hashlib.sha256(original).hexdigest() != revision:
        raise MutationError("stale", "Configuration changed. Refresh before trying again.")
    changed = _change_enabled(original.decode("utf-8"), extension_id, enabled).encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{path.name}.", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            current_owner = os.fstat(stream.fileno())
            if (current_owner.st_uid, current_owner.st_gid) != (before.st_uid, before.st_gid):
                os.fchown(stream.fileno(), before.st_uid, before.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
            stream.write(changed)
            stream.flush()
            os.fsync(stream.fileno())
        after = path.stat()
        if (
            path.is_symlink()
            or path.read_bytes() != original
            or (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_size) != (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_size)
        ):
            raise MutationError("stale", "Configuration changed while the update was being prepared.")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink()
    startup = ad.extensions.extension_config.get(extension_id)
    return {
        "id": extension_id,
        "configured_enabled": enabled,
        "restart_required": enabled != (startup.enabled if startup is not None else False),
        "config_revision": hashlib.sha256(changed).hexdigest(),
        "runtime_changed": False,
    }


async def set_enabled(handler: RequestHandler, data: object) -> dict[str, Any]:
    if (
        not isinstance(data, dict)
        or set(data) != {"extension", "enabled", "config_revision"}
        or not isinstance(data["extension"], str)
        or not _ID.fullmatch(data["extension"])
        or type(data["enabled"]) is not bool
        or not isinstance(data["config_revision"], str)
        or not _REVISION.fullmatch(data["config_revision"])
    ):
        raise MutationError("invalid_argument", "A captured extension configuration revision and boolean enablement are required.")
    context = handler.auth_context
    if context is None or context.method.startswith("legacy."):
        raise AuthenticationRequired("Managed administrator authentication is required")
    if data["extension"] == "admin" and not data["enabled"]:
        raise MutationError("forbidden", "Admin cannot disable itself. Use out-of-band configuration recovery.")
    manager = handler.AD.extensions
    async with manager.configuration_lock:
        await authorize(
            handler.AD.auth,
            context,
            ADMINISTRATOR,
            operation="stream.admin_extension_enablement.execute",
            source=handler.source,
        )
        if data["extension"] not in manager.records:
            configured, _, _ = await handler.AD.run_in_executor(_configuration, handler.AD)
            if configured is None:
                raise MutationError("unavailable", "Extension configuration is unavailable.")
            if data["extension"] not in configured:
                raise MutationError("not_found", "The configured or discovered extension is unavailable.")
        try:
            writing = asyncio.get_running_loop().run_in_executor(
                None, _persist, handler.AD, data["extension"], data["enabled"], data["config_revision"]
            )
            cancelled = False
            while True:
                try:
                    result = await asyncio.shield(writing)
                    break
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError
            return result
        except (OSError, UnicodeError, yaml.YAMLError) as error:
            manager.logger.error("Extension enablement persistence failed (%s)", type(error).__name__)
            raise MutationError("unavailable", "Extension enablement could not be persisted.") from None
