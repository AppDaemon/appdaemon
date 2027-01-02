"""Public extension discovery, activation, lifecycle and web hosting support."""

from __future__ import annotations

import asyncio
import importlib.metadata
import inspect
import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal
from urllib.parse import unquote, urlparse
from collections.abc import Mapping

from aiohttp import web
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from appdaemon.authorization import ADMINISTRATOR, AuthenticationRequired, AuthorizationDenied, Policy, authorize, external_authorization_handled
from appdaemon.auth import PreferenceDefinition
from appdaemon.version import __version__

if TYPE_CHECKING:
    from appdaemon.appdaemon import AppDaemon


class ExtensionConfig(BaseModel):
    """User-owned configuration for one installed extension."""

    enabled: bool = False
    model_config = ConfigDict(extra="allow")


ExtensionStatus = Literal["discovered", "disabled", "incompatible", "active", "failed"]


@dataclass
class WebManifest:
    path: str
    directory: str
    entrypoint: str = "index.html"
    spa: bool = False
    auth: Literal["public", "appdaemon"] = "public"


@dataclass(frozen=True)
class NavigationContribution:
    id: str
    label: str
    path: str
    group: str
    order: int
    icon: str | None = None
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ConfigurationAPI:
    path: str
    methods: tuple[str, ...]


@dataclass(frozen=True)
class ConfigurationContribution:
    id: str
    label: str
    labels: dict[str, str]
    path: str | None
    order: int
    icon: str | None
    capabilities: frozenset[str]
    api: tuple[ConfigurationAPI, ...]
    children: tuple[ConfigurationContribution, ...]


@dataclass
class ExtensionManifest:
    id: str
    manifest_version: int
    name: str | None = None
    description: str | None = None
    compatible_appdaemon: str | None = None
    web: WebManifest | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    navigation: tuple[NavigationContribution, ...] = ()
    configuration: tuple[ConfigurationContribution, ...] = ()


@dataclass
class ExtensionRecord:
    id: str
    name: str
    version: str
    status: ExtensionStatus
    web_entrypoint: str | None = None
    distribution: str = ""
    manifest: ExtensionManifest | None = None
    entry_point: EntryPoint | None = None
    manifest_path: Path | None = None
    package_root: Path | None = None
    error: str | None = None
    diagnostic: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "status": self.status,
            "web_entrypoint": self.web_entrypoint,
        }


@dataclass
class PendingHTTPRoute:
    method: str
    path: str
    handler: Callable[..., Awaitable[web.StreamResponse]]
    auth: Literal["appdaemon", "none"]
    name: str | None = None
    authorization: Policy | None = None


class ExtensionContext:
    """Deliberately limited public API passed to executable extensions."""

    def __init__(
        self,
        ad: "AppDaemon",
        record: ExtensionRecord,
        config: ExtensionConfig,
        http: Any,
        data_dir: Path,
    ) -> None:
        self._ad = ad
        self._record = record
        self._http = http
        self._pending_routes: list[PendingHTTPRoute] = []
        self._tasks: set[asyncio.Task[Any]] = set()
        self._cleanups: list[Callable[[], Any]] = []
        self._preferences_registered = False
        self._closed = False
        self._cleanup_errors: list[str] = []
        self.logger = ad.logging.get_child(f"_extension_{record.id}")
        self.extension_id = record.id
        self.extension_version = record.version
        self.config = config.model_dump(mode="python", exclude={"enabled"})
        self.loop = ad.loop
        self.data_dir = data_dir

    @property
    def config_dir(self) -> Path:
        """The user configuration directory, for reading and legacy migration."""
        return self._ad.storage.config_dir

    def _managed_directory(self, name: str) -> Path:
        root = self._ad.storage.storage_dir
        extensions = root / "extensions"
        directory = extensions / name
        try:
            if extensions.is_symlink() or directory.is_symlink():
                raise ValueError(f"Extension storage path must not be a symbolic link: {directory}")
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"Cannot create extension storage directory {directory}: {exc}") from exc
        return directory

    @property
    def storage_dir(self) -> Path:
        """Create and return this extension's durable private storage directory."""
        extension_id = self._record.id
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", extension_id) or extension_id == "shared":
            raise ValueError(f"Invalid extension identifier for managed storage: {extension_id!r}")
        return self._managed_directory(extension_id)

    @property
    def shared_storage_dir(self) -> Path:
        """Create and return the shared managed resources directory."""
        return self._managed_directory("shared")

    def register_http_endpoint(
        self,
        method: str,
        path: str,
        handler: Callable[..., Awaitable[web.StreamResponse]],
        *,
        auth: Literal["appdaemon", "none"] | None = None,
        name: str | None = None,
        authorization: Policy | None = None,
    ) -> None:
        """Queue an executable endpoint for all-or-nothing route commit."""
        self._require_open()
        if auth not in ("appdaemon", "none"):
            raise ValueError("Executable extension endpoints require auth='appdaemon' or auth='none'")
        if authorization is not None and not isinstance(authorization, Policy):
            raise TypeError("Endpoint authorization policy must be a Policy")
        method = method.upper()
        if not re.fullmatch(r"[A-Z]+", method):
            raise ValueError(f"Invalid HTTP method: {method}")
        if not path.startswith("/") or "*" in path:
            raise ValueError("Extension HTTP paths must start with '/' and cannot contain '*'")
        self._pending_routes.append(PendingHTTPRoute(method, path, handler, auth, name, authorization))

    def register_external_event(self, namespace: str, event: str):
        """Register a trusted producer for an externally visible general event."""
        self._require_open()
        return self._ad.events.register_external_event(namespace, event)

    def set_external_service_policy(self, namespace: str, domain: str, service: str, policy: Policy) -> None:
        """Set an external policy on a registered service."""
        self._require_open()
        self._ad.services.set_external_service_policy(namespace, domain, service, policy)

    def register_user_preferences(self, definitions: Mapping[str, PreferenceDefinition]) -> None:
        """Register preferences under this extension's immutable ID."""
        if self._closed or self._preferences_registered:
            raise ValueError("Extension preferences cannot be registered again")
        self._require_open()
        self._ad.auth._register_extension_preferences(self._record.id, definitions, self)
        self._preferences_registered = True
        self.add_cleanup(lambda: self._ad.auth._unregister_extension_preferences(self._record.id, self))

    def create_task(self, coroutine: Awaitable[Any], *, name: str | None = None) -> asyncio.Task[Any]:
        """Schedule an extension-owned asyncio task."""
        try:
            self._require_open()
        except RuntimeError:
            if inspect.iscoroutine(coroutine):
                coroutine.close()
            raise
        task = self.loop.create_task(coroutine, name=name or f"extension_{self._record.id}")
        self._ad.own_task(task)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def add_cleanup(self, cleanup: Callable[[], Any]) -> None:
        """Register synchronous or asynchronous cleanup for lifecycle failure and shutdown."""
        if self._closed:
            raise RuntimeError("The extension context is closed")
        self._cleanups.append(cleanup)

    def _require_open(self) -> None:
        if self._closed or getattr(self._ad, "stopping", False):
            raise RuntimeError("The extension context is closed or its runtime is shutting down")

    def now(self) -> Any:
        """A public, narrow clock facility."""
        return asyncio.get_running_loop().time()

    def _take_pending_routes(self) -> list[PendingHTTPRoute]:
        routes = list(self._pending_routes)
        self._pending_routes.clear()
        return routes

    async def close(self) -> None:
        """Cancel tasks and invoke registered cleanup callbacks in reverse order."""
        self._closed = True
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=3)

        while self._cleanups:
            cleanup = self._cleanups.pop()
            try:
                result = cleanup()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                self.logger.error("Extension cleanup callback failed (%s)", type(exc).__name__)
                self._cleanup_errors.append(type(exc).__name__)
        if any(not task.done() for task in self._tasks):
            raise RuntimeError("Extension-owned tasks did not retire")
        if self._cleanup_errors:
            raise RuntimeError("Extension cleanup failed")


class ExtensionManager:
    """Discovery and lifecycle coordinator for independently distributed extensions."""

    ACTIVATION_TIMEOUT = 10
    SHUTDOWN_TIMEOUT = 3
    CLEANUP_TIMEOUT = 3

    def __init__(self, ad: "AppDaemon", extension_config: dict[str, Any] | None = None) -> None:
        self.ad = ad
        self.logger = ad.logging.get_child("_extensions")
        self.records: dict[str, ExtensionRecord] = {}
        self.active_instances: dict[str, Any] = {}
        self.active_contexts: dict[str, ExtensionContext] = {}
        self._failed_retirements: dict[str, tuple[Any, ExtensionContext | None]] = {}
        self.extension_config = self._normalize_config(extension_config or {})
        self.pending_static_handlers: dict[str, PendingHTTPRoute] = {}
        self.committed_routes: dict[tuple[str, str], str] = {}
        self.configuration_lock = asyncio.Lock()
        self.discovery_failures: dict[str, ExtensionRecord] = {}
        self._discover()

    def _normalize_config(self, raw: dict[str, Any]) -> dict[str, ExtensionConfig]:
        result: dict[str, ExtensionConfig] = {}
        for extension_id, value in raw.items():
            if isinstance(value, ExtensionConfig):
                result[extension_id] = value
            elif isinstance(value, dict):
                result[extension_id] = ExtensionConfig.model_validate(value)
            else:
                raise ValueError(f"Invalid configuration for extension {extension_id}")
        return result

    def _discover(self) -> None:
        self.discovery_failures.clear()
        self._discovery_failures = 0
        self._discovery_duplicates = 0
        self.logger.debug("Discovering installed AppDaemon extension entry points")
        eps = sorted(
            importlib.metadata.entry_points(group="appdaemon.extensions"),
            key=lambda ep: (
                (ep.dist.metadata.get("Name") or ep.name).lower(),
                ep.name.lower(),
                ep.value,
            ),
        )
        for ep in eps:
            try:
                self.logger.debug("Checking AppDaemon extension entry point %s", ep.name)
                record = self._discover_entry_point(ep)
                self.logger.info("Discovered AppDaemon extension %s %s", record.id, record.version)
                existing = self.records.get(record.id)
                if existing is not None:
                    self._discovery_duplicates += 1
                    if existing.entry_point is not None:
                        first = existing.entry_point.value
                    else:
                        first = existing.distribution
                    existing.status = "failed"
                    existing.error = f"Duplicate extension identifier; package entry points {first} and {ep.value}"
                    existing.diagnostic = "DuplicateExtensionIdentifier"
                    existing.entry_point = None
                    self.logger.error("Rejected duplicate extension identifier '%s' from %s and %s", record.id, first, ep.value)
                    continue
                self.records[record.id] = record
                if record.status == "disabled":
                    self.logger.info("AppDaemon extension %s is disabled", record.id)
            except Exception as exc:
                # Discovery must never execute extension code or make startup fail.
                self._discovery_failures += 1
                identity = hashlib.sha256(f"{ep.dist.metadata.get('Name')}:{ep.name}:{ep.value}".encode()).hexdigest()
                self.discovery_failures[identity] = ExtensionRecord(
                    id=f"discovery:{identity}",
                    name=ep.dist.metadata.get("Name") or ep.name,
                    version=ep.dist.version or "unknown",
                    distribution=ep.dist.metadata.get("Name") or ep.name,
                    status="failed",
                    entry_point=ep,
                    diagnostic=f"DiscoveryFailed:{type(exc).__name__[:80]}",
                )
                self.logger.error(
                    "Failed to discover AppDaemon extension entry point %s (%s); check its manifest and package resources",
                    ep.name,
                    type(exc).__name__,
                )

        for extension_id, config in sorted(self.extension_config.items()):
            if config.enabled and extension_id not in self.records:
                self.logger.warning(
                    "Enabled AppDaemon extension %s could not be discovered; check its installation and manifest",
                    extension_id,
                )

    def _discover_entry_point(self, ep: EntryPoint) -> ExtensionRecord:
        manifest_path = self._locate_manifest(ep)
        if manifest_path is None:
            raise ValueError("Bundled manifest.toml could not be located without importing the extension package")
        raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))

        extension = raw.get("extension")
        if not isinstance(extension, dict):
            raise ValueError("Manifest is missing [extension]")
        extension_id = extension.get("id")
        manifest_version = extension.get("manifest_version")
        if not isinstance(extension_id, str) or not extension_id.strip():
            raise ValueError("Manifest extension.id must be a non-empty string")
        if extension_id.casefold() == "shared":
            raise ValueError("Manifest extension.id 'shared' is reserved")
        if manifest_version != 1:
            raise ValueError(f"Unsupported manifest schema version: {manifest_version}")

        web_manifest = None
        web_raw = raw.get("web")
        if web_raw is not None:
            if not isinstance(web_raw, dict):
                raise ValueError("Manifest [web] must be a table")
            path = web_raw.get("path")
            directory = web_raw.get("directory")
            if not isinstance(path, str) or not path.startswith("/") or path == "/":
                raise ValueError("Manifest web.path must be an absolute URL path below '/'")
            if not isinstance(directory, str) or not directory:
                raise ValueError("Manifest web.directory must be a non-empty package-relative directory")
            entrypoint = web_raw.get("entrypoint", "index.html")
            spa = web_raw.get("spa", False)
            auth = web_raw.get("auth", "public")
            if not isinstance(entrypoint, str):
                raise ValueError("Manifest web.entrypoint must be a string")
            if not isinstance(spa, bool):
                raise ValueError("Manifest web.spa must be a boolean")
            if auth not in ("public", "appdaemon"):
                raise ValueError("Manifest web.auth must be 'public' or 'appdaemon'")
            web_manifest = WebManifest(path.rstrip("/"), directory, entrypoint, spa, auth)

        dist = ep.dist
        distribution_name = dist.metadata.get("Name") or ep.name
        package_version = dist.version or "unknown"
        try:
            configuration = self._parse_configuration(raw.get("ui"), extension_id, web_manifest)
        except ValueError as exc:
            self.logger.warning("Ignoring invalid configuration contribution from extension %s: %s", extension_id, exc)
            configuration = ()
        manifest = ExtensionManifest(
            id=extension_id,
            manifest_version=manifest_version,
            name=extension.get("name") or distribution_name,
            description=extension.get("description") or dist.metadata.get("Summary"),
            compatible_appdaemon=extension.get("compatible_appdaemon"),
            web=web_manifest,
            metadata=raw.get("metadata", {}) if isinstance(raw.get("metadata", {}), dict) else {},
            navigation=self._parse_navigation(raw.get("ui"), extension_id, web_manifest),
            configuration=configuration,
        )

        record = ExtensionRecord(
            id=extension_id,
            name=manifest.name or distribution_name,
            version=package_version,
            status="discovered",
            web_entrypoint=web_manifest.path if web_manifest else None,
            distribution=distribution_name,
            manifest=manifest,
            entry_point=ep,
            manifest_path=manifest_path,
            package_root=manifest_path.parent,
        )

        configured = self.extension_config.get(extension_id)
        if configured is None or not configured.enabled:
            record.status = "disabled"

        self.logger.debug("Validating manifest for AppDaemon extension %s", extension_id)
        try:
            self._validate_manifest(record)
        except Exception as exc:
            record.status = "incompatible"
            record.diagnostic = f"ManifestIncompatible:{type(exc).__name__[:80]}"
            record.error = str(exc)
            self.logger.warning(
                "AppDaemon extension %s is incompatible or has an invalid manifest (%s)",
                extension_id,
                type(exc).__name__,
            )
        else:
            self.logger.debug("Validated manifest for AppDaemon extension %s", extension_id)
        return record

    def _parse_navigation(
        self, ui: Any, extension_id: str, web: WebManifest | None
    ) -> tuple[NavigationContribution, ...]:
        if ui is None:
            return ()
        if not isinstance(ui, dict) or set(ui) - {"navigation", "configuration"}:
            raise ValueError("Manifest [ui] contains unsupported contribution types")
        entries = ui.get("navigation", [])
        if not isinstance(entries, list):
            raise ValueError("Manifest ui.navigation must be an array of tables")
        if not entries:
            return ()
        if web is None or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", extension_id):
            raise ValueError("Navigation requires a web root and a valid extension id")
        if not self._safe_navigation_path(web.path, absolute=True):
            raise ValueError("Navigation web root contains unsafe path segments")
        registered = {item["id"] for item in self.ad.auth.list_capabilities()}
        result: list[NavigationContribution] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {"id", "label", "icon", "path", "group", "order", "capabilities"}:
                raise ValueError("Invalid navigation contribution fields")
            item_id, label, icon = entry.get("id"), entry.get("label"), entry.get("icon")
            path, group, order = entry.get("path"), entry.get("group"), entry.get("order", 0)
            required = entry.get("capabilities", [])
            if not isinstance(item_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", item_id) or item_id in seen:
                raise ValueError("Invalid or duplicate navigation id")
            if not all(
                isinstance(value, str) and 0 < len(value) <= 80 and value.strip() == value
                and not any(ord(ch) < 32 or ord(ch) == 127 or ch in "<>&" for ch in value)
                for value in (label, group)
            ):
                raise ValueError("Invalid navigation label or group")
            if icon is not None and (not isinstance(icon, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", icon)):
                raise ValueError("Invalid navigation icon")
            if not isinstance(path, str) or not self._safe_navigation_path(path):
                raise ValueError("Invalid navigation destination")
            if isinstance(order, bool) or not isinstance(order, int) or not -100000 <= order <= 100000:
                raise ValueError("Invalid navigation order")
            if not isinstance(required, list) or not all(isinstance(cap, str) and cap in registered for cap in required) or len(set(required)) != len(required):
                raise ValueError("Invalid navigation capabilities")
            seen.add(item_id)
            result.append(NavigationContribution(item_id, label, path, group, order, icon, frozenset(required)))
        return tuple(result)

    def _parse_configuration(
        self, ui: Any, extension_id: str, web: WebManifest | None
    ) -> tuple[ConfigurationContribution, ...]:
        if ui is None or not isinstance(ui, dict) or "configuration" not in ui:
            return ()
        config = ui["configuration"]
        if not isinstance(config, dict) or set(config) != {"version", "items"} or type(config["version"]) is not int or config["version"] != 1:
            raise ValueError("Unsupported configuration contribution version or fields")
        if web is None or extension_id in {"admin", "appdaemon"} or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", extension_id) or not self._safe_navigation_path(web.path, absolute=True):
            raise ValueError("Configuration requires a safe web root and extension id")
        registered = {item["id"] for item in self.ad.auth.list_capabilities()}
        seen: set[str] = set()

        def valid_label(value: Any) -> bool:
            return isinstance(value, str) and 0 < len(value) <= 80 and value.strip() == value and not any(
                ord(ch) < 32 or ord(ch) == 127 or ch in "<>&" for ch in value
            )

        def parse_items(entries: Any, depth: int) -> tuple[ConfigurationContribution, ...]:
            if not isinstance(entries, list) or depth > 8:
                raise ValueError("Invalid configuration hierarchy")
            result = []
            for entry in entries:
                if not isinstance(entry, dict) or set(entry) - {"id", "label", "labels", "icon", "path", "order", "capabilities", "api", "children"}:
                    raise ValueError("Invalid configuration contribution fields")
                item_id, label = entry.get("id"), entry.get("label")
                labels, icon, path = entry.get("labels", {}), entry.get("icon"), entry.get("path")
                order, required = entry.get("order", 0), entry.get("capabilities", [])
                if not isinstance(item_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", item_id) or item_id in seen or len(seen) >= 200:
                    raise ValueError("Invalid or duplicate configuration id")
                seen.add(item_id)
                if not valid_label(label) or not isinstance(labels, dict) or any(
                    not isinstance(locale, str) or not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", locale) or not valid_label(value)
                    for locale, value in labels.items()
                ):
                    raise ValueError("Invalid configuration label")
                if icon is not None and (not isinstance(icon, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", icon)):
                    raise ValueError("Invalid configuration icon")
                if path is not None and (not isinstance(path, str) or not self._safe_navigation_path(path)):
                    raise ValueError("Invalid configuration destination")
                if type(order) is not int or not -100000 <= order <= 100000:
                    raise ValueError("Invalid configuration order")
                if not isinstance(required, list) or not all(isinstance(cap, str) and cap in registered for cap in required) or len(set(required)) != len(required):
                    raise ValueError("Invalid configuration capabilities")
                api_raw = entry.get("api", [])
                if not isinstance(api_raw, list) or len(api_raw) > 16 or (api_raw and path is None):
                    raise ValueError("Invalid configuration API declarations")
                api: list[ConfigurationAPI] = []
                api_paths: set[str] = set()
                for endpoint in api_raw:
                    if not isinstance(endpoint, dict) or set(endpoint) != {"path", "methods"}:
                        raise ValueError("Invalid configuration API declaration")
                    api_path, methods = endpoint["path"], endpoint["methods"]
                    if (
                        not isinstance(api_path, str) or not self._safe_navigation_path(api_path)
                        or api_path == "/" or api_path.strip("/") in api_paths
                        or not isinstance(methods, list) or not methods
                        or not all(method in ("GET", "POST", "PUT", "PATCH", "DELETE") for method in methods)
                        or len(set(methods)) != len(methods)
                    ):
                        raise ValueError("Invalid configuration API route or methods")
                    api_paths.add(api_path.strip("/"))
                    api.append(ConfigurationAPI(api_path, tuple(methods)))
                raw_children = entry.get("children", [])
                if not isinstance(raw_children, list):
                    raise ValueError("Invalid configuration hierarchy")
                children = parse_items(raw_children, depth + 1) if raw_children else ()
                if not path and not children:
                    raise ValueError("Configuration category has no content")
                result.append(ConfigurationContribution(item_id, label, labels, path, order, icon, frozenset(required), tuple(api), children))
            return tuple(result)

        return parse_items(config["items"], 1)

    def ui_configuration(self, capabilities: frozenset[str]) -> list[dict[str, Any]]:
        def visible(items: tuple[ConfigurationContribution, ...], record: ExtensionRecord) -> list[dict[str, Any]]:
            result = []
            for item in items:
                if not item.capabilities <= capabilities:
                    continue
                children = visible(item.children, record)
                if item.path is None and not children:
                    continue
                contribution: dict[str, Any] = {
                    "id": f"{record.id}:{item.id}",
                    "label": item.label,
                    "labels": item.labels,
                    "order": item.order,
                    "capabilities": sorted(item.capabilities),
                    "children": children,
                }
                if item.path is not None:
                    assert record.manifest is not None and record.manifest.web is not None
                    contribution["path"] = f"{record.manifest.web.path.rstrip('/')}/{item.path.lstrip('/')}"
                    contribution["root"] = record.manifest.web.path
                    contribution["api"] = [
                        {"path": f"{record.manifest.web.path.rstrip('/')}/{endpoint.path.lstrip('/')}", "methods": list(endpoint.methods)}
                        for endpoint in item.api
                    ]
                if item.icon is not None:
                    contribution["icon"] = item.icon
                result.append(contribution)
            return sorted(result, key=lambda item: (item["order"], item["id"]))

        contributions = []
        for record in self.records.values():
            if record.status == "active" and record.manifest is not None and record.manifest.web is not None:
                contributions.extend(visible(record.manifest.configuration, record))
        return sorted(contributions, key=lambda item: (item["order"], item["id"]))

    @staticmethod
    def _safe_navigation_path(path: str, *, absolute: bool = False) -> bool:
        if not path or (absolute and not path.startswith("/")) or "//" in path:
            return False
        parts = path.strip("/").split("/")
        if path == "/":
            return not absolute
        return all(part not in ("", ".", "..") and re.fullmatch(r"[A-Za-z0-9._~-]+", part) for part in parts)

    def ui_navigation(self, capabilities: frozenset[str]) -> list[dict[str, Any]]:
        contributions: list[dict[str, Any]] = []
        for record in self.records.values():
            manifest = record.manifest
            if record.status != "active" or manifest is None or manifest.web is None:
                continue
            for item in manifest.navigation:
                if not item.capabilities <= capabilities:
                    continue
                contribution = {
                    "id": f"{record.id}:{item.id}",
                    "label": item.label,
                    "path": f"{manifest.web.path.rstrip('/')}/{item.path.lstrip('/')}",
                    "group": item.group,
                    "order": item.order,
                }
                if item.icon is not None:
                    contribution["icon"] = item.icon
                contributions.append(contribution)
        return sorted(contributions, key=lambda item: (item["group"], item["order"], item["id"]))

    def _locate_manifest(self, ep: EntryPoint) -> Path | None:
        module_name = ep.module if getattr(ep, "module", None) else ep.value.split(":", 1)[0]
        module_path = PurePosixPath(*module_name.split("."))
        candidate_suffix = f"{module_path.as_posix()}/manifest.toml"

        dist = ep.dist
        files = dist.files or []
        for distribution_file in files:
            relative = distribution_file.as_posix().lstrip("./")
            if relative == candidate_suffix or relative.endswith("/" + candidate_suffix):
                candidate = Path(dist.locate_file(distribution_file))
                if candidate.is_file():
                    return candidate.resolve()

        for candidate in (
            Path(dist.locate_file(module_path / "manifest.toml")),
            Path(dist.locate_file(PurePosixPath("src") / module_path / "manifest.toml")),
        ):
            if candidate.is_file():
                return candidate.resolve()

        direct_url_text = dist.read_text("direct_url.json")
        if direct_url_text:
            try:
                direct_url = json.loads(direct_url_text)
                url = direct_url.get("url")
                parsed = urlparse(url) if isinstance(url, str) else None
                if parsed and parsed.scheme == "file":
                    source_root = Path(unquote(parsed.path)).resolve()
                    for candidate in (
                        source_root / module_path / "manifest.toml",
                        source_root / "src" / module_path / "manifest.toml",
                    ):
                        if candidate.is_file():
                            return candidate.resolve()
            except (json.JSONDecodeError, OSError, ValueError):
                pass
        return None

    def _validate_manifest(self, record: ExtensionRecord) -> None:
        manifest = record.manifest
        assert manifest is not None
        if manifest.compatible_appdaemon:
            if not self._appdaemon_version_compatible(manifest.compatible_appdaemon):
                raise ValueError(
                    f"Extension requires AppDaemon {manifest.compatible_appdaemon}; "
                    f"installed version is {__version__}"
                )

        if manifest.web:
            if not re.fullmatch(r"/[A-Za-z0-9_.~/-]*", manifest.web.path):
                raise ValueError("Manifest web.path contains unsupported characters")
            if not record.package_root:
                raise ValueError("Extension package root could not be resolved")
            asset_root = (record.package_root / manifest.web.directory).resolve()
            try:
                asset_root.relative_to(record.package_root.resolve())
            except ValueError as exc:
                raise ValueError("Manifest web.directory escapes the extension package") from exc
            if not asset_root.is_dir():
                raise ValueError(f"Missing extension web asset directory: {manifest.web.directory}")
            entrypoint = (asset_root / manifest.web.entrypoint).resolve()
            try:
                entrypoint.relative_to(asset_root)
            except ValueError as exc:
                raise ValueError("Manifest web.entrypoint escapes the web asset directory") from exc
            if not entrypoint.is_file():
                raise ValueError(f"Missing extension web entry point: {manifest.web.entrypoint}")

    @staticmethod
    def _appdaemon_version_compatible(constraint: str) -> bool:
        try:
            specifier = SpecifierSet(constraint)
        except InvalidSpecifier as exc:
            raise ValueError(f"Invalid compatible_appdaemon specifier: {constraint}") from exc
        try:
            version = Version(__version__)
        except InvalidVersion as exc:
            raise ValueError(f"Invalid installed AppDaemon version: {__version__}") from exc
        return version in specifier

    def public_registry(self) -> list[dict[str, Any]]:
        return [record.public() for record in sorted(self.records.values(), key=lambda item: item.id)]

    async def activate_all(self) -> None:
        for extension_id in sorted(self.records):
            record = self.records[extension_id]
            if record.status not in ("discovered",):
                continue
            await self._activate(record)
        discovery_failures = getattr(self, "_discovery_failures", 0) + getattr(self, "_discovery_duplicates", 0)
        self.logger.info(
            "AppDaemon extensions: %d discovered, %d active, %d disabled, %d failed",
            len(self.records) + discovery_failures,
            sum(record.status == "active" for record in self.records.values()),
            sum(record.status == "disabled" for record in self.records.values()),
            discovery_failures + sum(record.status in ("failed", "incompatible") for record in self.records.values()),
        )

    async def _activate(self, record: ExtensionRecord) -> None:
        assert record.entry_point is not None
        context: ExtensionContext | None = None
        extension: Any = None
        phase = "loading"
        try:
            self.logger.info("Initializing AppDaemon extension %s", record.id)
            extension = await asyncio.wait_for(
                self.ad.run_in_executor(record.entry_point.load),
                timeout=self.ACTIVATION_TIMEOUT,
            )
            if isinstance(extension, type):
                extension = extension()

            config = self.extension_config.get(record.id, ExtensionConfig(enabled=True))
            data_dir = self.ad.config_dir / "extensions" / record.id
            context = ExtensionContext(
                self.ad,
                record,
                config,
                getattr(self.ad, "http", None),
                data_dir,
            )

            phase = "initialization"
            if hasattr(extension, "initialize"):
                await asyncio.wait_for(extension.initialize(context), timeout=self.ACTIVATION_TIMEOUT)
            phase = "startup"
            if hasattr(extension, "start"):
                await asyncio.wait_for(extension.start(), timeout=self.ACTIVATION_TIMEOUT)

            phase = "route registration"
            pending_routes = context._take_pending_routes()
            static_routes = self._validate_static_route(record)
            self._validate_complete_pending_set(record, static_routes, pending_routes)
            self._commit_static_and_http_routes(record, static_routes, pending_routes)

            self.active_instances[record.id] = extension
            self.active_contexts[record.id] = context
            record.status = "active"
            if static_routes or pending_routes:
                self.logger.info(
                    "Activated AppDaemon extension %s %s at %s",
                    record.id,
                    record.version,
                    record.manifest.web.path if record.manifest and record.manifest.web else f"/extensions/{record.id}",
                )
            else:
                self.logger.info("Activated AppDaemon extension %s %s", record.id, record.version)
        except asyncio.CancelledError:
            await self._cleanup_failed_activation(record, extension, context)
            raise
        except asyncio.CancelledError:
            record.status = "failed"
            record.error = "Activation cancelled"
            await self._cleanup_failed_activation(record, extension, context)
            raise
        except Exception as exc:
            record.status = "failed"
            record.diagnostic = f"ActivationFailed:{phase}:{type(exc).__name__[:80]}"
            if isinstance(exc, asyncio.TimeoutError):
                record.error = f"Activation timed out after {self.ACTIVATION_TIMEOUT} seconds"
                self.logger.warning(
                    "Timed out activating AppDaemon extension %s during %s after %s seconds",
                    record.id,
                    phase,
                    self.ACTIVATION_TIMEOUT,
                )
            else:
                record.error = str(exc)
                self.logger.error(
                    "Failed to activate AppDaemon extension %s during %s (%s)",
                    record.id,
                    phase,
                    type(exc).__name__,
                )
            try:
                await self._cleanup_failed_activation(record, extension, context)
            except RuntimeError as error:
                self.logger.error(
                    "Failed activation retirement remains incomplete for extension %s (%s)",
                    record.id,
                    type(error).__name__,
                )

    async def _cleanup_failed_activation(
        self,
        record: ExtensionRecord,
        extension: Any,
        context: ExtensionContext | None,
    ) -> None:
        self._failed_retirements[record.id] = (extension, context)
        if context is not None:
            context._take_pending_routes()
        stop_failed = False
        if extension is not None and hasattr(extension, "stop"):
            try:
                await asyncio.wait_for(extension.stop(), timeout=self.SHUTDOWN_TIMEOUT)
            except asyncio.TimeoutError:
                self.logger.warning("Timed out stopping failed AppDaemon extension %s", record.id)
                stop_failed = True
            except Exception as exc:
                self.logger.error("Failed to clean up AppDaemon extension %s (%s)", record.id, type(exc).__name__)
                stop_failed = True
        if context is not None:
            await context.close()
        if stop_failed:
            raise RuntimeError(f"Failed to retire extension '{record.id}'")
        self._failed_retirements.pop(record.id, None)
        self.active_instances.pop(record.id, None)
        self.active_contexts.pop(record.id, None)

    def _validate_static_route(
        self, record: ExtensionRecord
    ) -> list[PendingHTTPRoute]:
        manifest = record.manifest
        if manifest is None or manifest.web is None or record.package_root is None:
            return []
        web_manifest = manifest.web
        asset_root = (record.package_root / web_manifest.directory).resolve()
        base = web_manifest.path.rstrip("/")

        async def asset_handler(request: web.Request) -> web.StreamResponse:
            tail = request.match_info.get("tail", "").lstrip("/")
            if not tail:
                relative = web_manifest.entrypoint
            else:
                relative = tail
            target = (asset_root / relative).resolve()
            try:
                target.relative_to(asset_root)
            except ValueError:
                return web.Response(status=403)
            if not target.is_file():
                if web_manifest.spa:
                    target = (asset_root / web_manifest.entrypoint).resolve()
                    if target.is_file():
                        return web.FileResponse(target)
                return web.Response(status=404)
            return web.FileResponse(target)

        async def public_or_authenticated(request: web.Request) -> web.StreamResponse:
            if record.status != "active":
                return web.Response(status=404)
            http = getattr(self.ad, "http", None)
            if web_manifest.auth == "appdaemon" and http is not None:
                if not await http.is_authorized(request):
                    return web.Response(status=401)
            if request.path == base:
                raise web.HTTPFound(location=request.rel_url.with_path(f"{base}/", keep_query=True))
            return await asset_handler(request)

        return [
            PendingHTTPRoute("GET", base, public_or_authenticated, "none", f"extension_{record.id}_static"),
            PendingHTTPRoute("GET", f"{base}/{{tail:.*}}", public_or_authenticated, "none", f"extension_{record.id}_static_tail"),
        ]

    @staticmethod
    def _path_segments(path: str) -> tuple[str, ...]:
        return tuple(segment for segment in path.strip("/").split("/") if segment)

    @classmethod
    def _namespaces_overlap(cls, first: str, second: str) -> bool:
        first_parts = cls._path_segments(first)
        second_parts = cls._path_segments(second)
        if not first_parts or not second_parts:
            return False
        width = min(len(first_parts), len(second_parts))
        return first_parts[:width] == second_parts[:width]

    def _validate_namespace_ownership(
        self,
        record: ExtensionRecord,
        static_routes: list[PendingHTTPRoute],
        executable_routes: list[PendingHTTPRoute],
    ) -> None:
        manifest = record.manifest
        web_namespace = manifest.web.path if manifest is not None and manifest.web is not None else None
        owned_namespace = web_namespace or f"/extensions/{record.id}"

        reserved = {
            "api",
            "app",
            "livez",
            "readyz",
            "favicon.ico",
            "javascript",
            "fonts",
            "webfonts",
            "images",
            "css",
            "aui",
            "local",
            "list",
            "admin",
            "docs",
        }
        owner_root = self._path_segments(owned_namespace)
        if owner_root and owner_root[0] in reserved:
            if owner_root[0] == "docs":
                self.logger.error(
                    "Extension %s cannot use /docs: this namespace is reserved for Core documentation; "
                    "change the extension web path",
                    record.id,
                )
            raise ValueError(
                f"Extension {record.id} owns reserved AppDaemon namespace {owned_namespace}"
            )

        for route in executable_routes:
            if "{" in route.path or "}" in route.path:
                raise ValueError(
                    f"Extension {record.id} executable route {route.path} cannot use dynamic path parameters"
                )
            if not (
                route.path == owned_namespace
                or route.path.startswith(owned_namespace.rstrip("/") + "/")
            ):
                raise ValueError(
                    f"Extension {record.id} executable route {route.path} is outside owned namespace {owned_namespace}"
                )

        for static_route in static_routes:
            static_namespace = static_route.path
            if "{" in static_namespace or "}" in static_namespace:
                if ":.*" not in static_namespace:
                    raise ValueError(f"Extension {record.id} has an invalid static namespace")
                static_namespace = static_namespace.replace("/{tail:.*}", "")
            for other_id, other_record in self.records.items():
                if other_id == record.id:
                    continue
                other_manifest = other_record.manifest
                if other_manifest is None or other_manifest.web is None:
                    continue
                if self._namespaces_overlap(static_namespace, other_manifest.web.path):
                    raise ValueError(
                        f"Extension {record.id} web namespace {static_namespace} overlaps extension "
                        f"{other_id} namespace {other_manifest.web.path}"
                    )

        if not owned_namespace.startswith("/extensions/"):
            http = getattr(self.ad, "http", None)
            if http is not None:
                for route in http.app.router.routes():
                    canonical = route.resource.canonical if route.resource is not None else ""
                    if canonical and self._namespaces_overlap(owned_namespace, canonical):
                        if not canonical.startswith("/"):
                            continue
                        raise ValueError(
                            f"Extension {record.id} namespace {owned_namespace} overlaps core route {canonical}"
                        )

    def _validate_complete_pending_set(
        self,
        record: ExtensionRecord,
        static_routes: list[PendingHTTPRoute],
        executable_routes: list[PendingHTTPRoute],
    ) -> None:
        all_routes = static_routes + executable_routes
        self._validate_namespace_ownership(record, static_routes, executable_routes)
        seen: set[tuple[str, str]] = set()
        for route in all_routes:
            key = (route.method, route.path)
            if key in seen:
                raise ValueError(f"Extension {record.id} registers duplicate route {route.method} {route.path}")
            seen.add(key)
            if not isinstance(route.auth, str) or route.auth not in ("appdaemon", "none"):
                raise ValueError(
                    f"Extension {record.id} endpoint {route.method} {route.path} has no explicit authentication policy"
                )

        for method, path in seen:
            owner = getattr(self, "committed_routes", {}).get((method, path))
            if owner is not None and owner != record.id:
                raise ValueError(
                    f"Extension {record.id} route {method} {path} is already owned by extension {owner}"
                )

        names: set[str] = set()
        temp_app = web.Application()
        for route in all_routes:
            if route.name:
                if route.name in names:
                    raise ValueError(f"Extension {record.id} registers duplicate route name {route.name}")
                names.add(route.name)
            try:
                temp_app.router.add_route(route.method, route.path, route.handler, name=route.name)
            except Exception as exc:
                raise ValueError(
                    f"Extension {record.id} has invalid route {route.method} {route.path}: {exc}"
                ) from exc

        http = getattr(self.ad, "http", None)
        if http is not None:
            existing: set[tuple[str, str]] = set()
            for route in http.app.router.routes():
                canonical = route.resource.canonical if route.resource is not None else ""
                method = getattr(route, "method", None)
                if method is not None and method != "*":
                    existing.add((method, canonical))
            conflicts = seen & existing
            if conflicts:
                method, path = sorted(conflicts)[0]
                raise ValueError(f"Extension {record.id} conflicts with existing route {method} {path}")

    def _commit_static_and_http_routes(
        self,
        record: ExtensionRecord,
        static_routes: list[PendingHTTPRoute],
        executable_routes: list[PendingHTTPRoute],
    ) -> None:
        http = getattr(self.ad, "http", None)
        if http is None:
            if static_routes or executable_routes:
                raise RuntimeError("Extension HTTP routes require AppDaemon HTTP to be enabled")
            return

        try:
            for index, route in enumerate(static_routes + executable_routes):
                handler = route.handler
                original_handler = handler

                async def active_only(
                    request: web.Request,
                    _handler: Callable[..., Awaitable[web.StreamResponse]] = original_handler,
                ) -> web.StreamResponse:
                    if record.status != "active":
                        return web.Response(status=404)
                    return await _handler(request)

                handler = active_only
                if index < len(static_routes) and record.manifest and record.manifest.web and record.manifest.web.auth == "public":
                    setattr(handler, "__public_static_route__", True)
                if index >= len(static_routes):
                    gated_handler = handler

                    async def authenticated(
                        request: web.Request,
                        _handler: Callable[..., Awaitable[web.StreamResponse]] = gated_handler,
                        _auth: str = route.auth,
                        _policy: Policy = route.authorization or ADMINISTRATOR,
                    ) -> web.StreamResponse:
                        from .http import AUTH_CONTEXT_KEY, MANAGED_AUTH_KEY

                        if _auth == "appdaemon" and not await http.is_authorized(request):
                            return web.Response(status=401)
                        if request.get(MANAGED_AUTH_KEY, False):
                            try:
                                await authorize(
                                    self.ad.auth, request.get(AUTH_CONTEXT_KEY), _policy,
                                    operation="extension.endpoint", source=request.remote, legacy_allowed=True,
                                )
                            except AuthenticationRequired:
                                return web.Response(status=401)
                            except AuthorizationDenied:
                                return web.Response(status=403)
                            except SQLAlchemyError as error:
                                self.logger.error("Extension authorization failed: %s", type(error).__name__)
                                return web.Response(status=503)
                        return await _handler(request)

                    handler = authenticated
                handler = external_authorization_handled(handler)
                method_add = getattr(http.app.router, f"add_{route.method.lower()}", None)
                if method_add is None:
                    raise ValueError(f"Unsupported HTTP method {route.method}")
                method_add(route.path, handler, name=route.name)
                getattr(self, "committed_routes", {})[(route.method, route.path)] = record.id
                is_static = index < len(static_routes)
                self.logger.debug(
                    "Registered %s %s route for AppDaemon extension %s",
                    route.method,
                    "static" if is_static else "executable",
                    record.id,
                )
        except Exception:
            for key, owner in list(getattr(self, "committed_routes", {}).items()):
                if owner == record.id:
                    del self.committed_routes[key]
            record.status = "failed"
            raise

    async def stop(self) -> None:
        extension_ids = list(reversed(dict.fromkeys((*self.active_instances, *self._failed_retirements))))
        errors: list[str] = []

        async def stop_one(extension_id: str) -> None:
            instance = self.active_instances.get(extension_id)
            context = self.active_contexts.get(extension_id)
            if extension_id in self._failed_retirements:
                instance, context = self._failed_retirements[extension_id]
            self.logger.info("Stopping AppDaemon extension %s", extension_id)
            if instance is not None and hasattr(instance, "stop"):
                try:
                    await asyncio.wait_for(instance.stop(), timeout=self.SHUTDOWN_TIMEOUT)
                except asyncio.TimeoutError:
                    self.logger.warning("Timed out stopping AppDaemon extension %s", extension_id)
                    errors.append(extension_id)
                except Exception as exc:
                    self.logger.error("Failed to stop AppDaemon extension %s (%s)", extension_id, type(exc).__name__)
                    errors.append(extension_id)
            if context is not None:
                try:
                    await asyncio.wait_for(context.close(), timeout=self.CLEANUP_TIMEOUT)
                except asyncio.TimeoutError:
                    self.logger.warning("Timed out cleaning up AppDaemon extension %s", extension_id)
                    errors.append(extension_id)
                except Exception as exc:
                    self.logger.error("Failed to clean up AppDaemon extension %s (%s)", extension_id, type(exc).__name__)
                    errors.append(extension_id)
            if extension_id in errors:
                return
            self.active_instances.pop(extension_id, None)
            self.active_contexts.pop(extension_id, None)
            self._failed_retirements.pop(extension_id, None)
            record = self.records.get(extension_id)
            if record is not None:
                record.status = "disabled"

        for extension_id in extension_ids:
            await stop_one(extension_id)
        if errors:
            raise RuntimeError(f"Failed to retire {len(set(errors))} extensions")
