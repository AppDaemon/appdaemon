import asyncio
import contextlib
import copy
import cProfile
import functools
import hashlib
import importlib
import inspect
import io
import json
import logging
import os
import pstats
import subprocess
import sys
import threading
import traceback
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial, wraps
from graphlib import CycleError
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import ValidationError

from . import exceptions as ade
from .dependency import DependencyResolutionFail, find_all_dependents, get_full_module_name, reverse_graph, topo_sort
from .dependency_manager import DependencyManager
from .models.config import AllAppConfig, AppConfig, GlobalModule
from .models.config.app import SequenceConfig
from .models.internal.app_management import (
    LifecycleOperation,
    LifecycleEffect,
    LoadingActions,
    ManagedObject,
    UpdateActions,
    UpdateMode,
)
from .models.internal.file_check import FileCheck
from .runtime_dependencies import RuntimeDependencyObserver
from .utils.file import read_config_file, recursive_get_files, write_config_file
from .utils.file.yaml import yaml_secret_context
from .utils.functools import format_exception, warning_decorator
from .utils.log_context import log_event_processing
from .utils.misc import deep_compare, rreplace
from .utils.threading import executor_decorator, run_in_executor

if TYPE_CHECKING:
    from .adapi import ADAPI
    from .adbase import ADBase
    from .appdaemon import AppDaemon
    from .plugin_management import PluginBase

T = TypeVar("T")
_lifecycle_path: ContextVar[tuple[str, ...]] = ContextVar("app_lifecycle_path", default=())
_scanner_plan_snapshot: ContextVar["ScannerSnapshot | None"] = ContextVar(
    "scanner_plan_snapshot",
    default=None,
)


class LifecycleCycleError(RuntimeError):
    pass


class LifecycleConflictError(RuntimeError):
    pass


class LifecycleRequestRejected(RuntimeError):
    def __init__(self, code: Literal["not_found", "stale", "conflict"], message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ScannerSnapshot:
    config_files: dict[Path, tuple[int, int]]
    python_files: dict[Path, tuple[int, int]]
    app_generations: dict[str, str]


@dataclass
class ScannerRequest:
    plugin_ns: str | None
    mode: UpdateMode
    update_actions: UpdateActions | None
    completion: asyncio.Future[None] | None = None


INITIALIZING = "initializing"
INITIALIZE_ERROR = "initialize_error"
COMPILE_ERROR = "compile_error"
FAILED_STATES = frozenset({INITIALIZE_ERROR, COMPILE_ERROR})
"""App states that mean the app is not running because of an error in it, as opposed to a missing dependency"""


class AppManagement:
    """Subsystem container for managing app lifecycles"""

    AD: "AppDaemon"
    """Reference to the top-level AppDaemon container object
    """
    ext: Literal[".yaml", ".toml"]
    logger: Logger
    """Standard python logger named ``AppDaemon._app_management``
    """
    name: str = "_app_management"
    error: Logger
    """Standard python logger named ``Error``
    """
    filter_files: dict[str, float]
    """Dictionary of the modified times of the filter files and their paths.
    """
    objects: dict[str, ManagedObject]
    """Dictionary of dictionaries with the instantiated apps, plugins, and sequences along with some metadata. Gets populated by

    - ``self.init_object``, which instantiates the app classes
    - ``self.init_plugin_object``
    - ``self.init_sequence_object``
    """
    active_apps: set[str]
    inactive_apps: set[str]
    non_apps: set[str] = {"global_modules", "sequence"}
    check_app_updates_profile_stats: str = ""
    check_updates_lock: asyncio.Lock

    dependency_manager: DependencyManager

    reversed_graph: dict[str, set[str]] = {}
    """Dictionary that maps full module names to sets of those that depend on them
    """

    active_apps_sensor: str = "sensor.active_apps"
    inactive_apps_sensor: str = "sensor.inactive_apps"
    total_apps_sensor: str = "sensor.total_apps"

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.runtime_dependencies = RuntimeDependencyObserver()
        self.check_updates_lock = asyncio.Lock()
        self.scan_lock = asyncio.Lock()
        self._scanner_active = False
        self._pending_scanner_requests: deque[ScannerRequest] = deque()
        self._app_transition_locks: dict[str, asyncio.Lock] = {}
        self._app_starts_in_progress: set[str] = set()
        self._module_locks: dict[str, asyncio.Lock] = {}
        self._scanner_reserved_apps: set[str] = set()
        self.logger = ad.logging.get_child(self.name)
        self.error = ad.logging.get_error()
        self.diag = ad.logging.get_diag()
        self.filter_files = {}
        self.objects = {}
        # Namespace -> apps that were stopped when the plugin failed.
        self.stopped_plugin_apps: dict[str, set[str]] = {}
        self.last_app_namespaces: dict[str, str] = {}
        self.stale_namespace_apps: set[str] = set()
        self.dependency_stopped_by: dict[str, set[str]] = {}
        self.manually_stopped_apps: set[str] = set()
        self.deferred_app_starts: set[str] = set()
        self.cancelled_app_start_seeds: set[str] = set()
        self.pending_app_start_reservations: dict[str, set[asyncio.Event]] = {}
        self.lifecycle_operations: deque[LifecycleOperation] = deque(maxlen=256)

        # Add Path for adbase
        self.AD.import_path_ownership.add(os.path.dirname(__file__))

        #
        # Register App Services
        #
        register = partial(self.AD.services.register_service, namespace="admin", domain="app", callback=self.manage_services)
        services = {"start", "stop", "restart", "disable", "enable", "reload", "create", "edit", "remove"}
        for service in services:
            register(service=service)

        self.active_apps = set()
        self.inactive_apps = set()

        # Apply the profiler_decorator if the config option is enabled
        if self.AD.check_app_updates_profile:
            self.check_app_updates = self.profiler_decorator(self.check_app_updates)

    @property
    def config_filecheck(self) -> FileCheck:
        """Property that aliases the ``FileCheck`` instance for the app config files"""
        return self.dependency_manager.app_deps.files

    @property
    def python_filecheck(self) -> FileCheck:
        """Property that aliases the ``FileCheck`` instance for the app python files"""
        return self.dependency_manager.python_deps.files

    @property
    def module_dependencies(self) -> dict[str, set[str]]:
        return self.dependency_manager.python_deps.dep_graph

    @property
    def app_config(self) -> AllAppConfig:
        """Keeps track of which module and class each app comes from, along with any associated global modules."""
        return self.dependency_manager.app_deps.app_config

    def _log_app_config_shadows(self, previous: dict[Path, Path] | None = None) -> None:
        previous = previous or {}
        current = self.dependency_manager.app_deps.shadowed_config_files
        for shadowed, selected in sorted(current.items()):
            if previous.get(shadowed) != selected:
                self.logger.warning("Ignoring app configuration %s because %s takes precedence", shadowed, selected)
        for shadowed, selected in sorted(previous.items()):
            if shadowed not in current:
                self.logger.info("App configuration %s is no longer shadowed by %s", shadowed, selected)

    @property
    def running_apps(self) -> set[str]:
        return set(app_name for app_name, mo in self.objects.items() if mo.running)

    def is_app_running(self, app_name: str) -> bool:
        match self.objects.get(app_name):
            case ManagedObject(type="app", running=bool(running)):
                return running
        return False

    @property
    def loaded_globals(self) -> set[str]:
        return set(g for g, cfg in self.app_config.root.items() if isinstance(cfg, GlobalModule) and cfg.module_name in sys.modules)

    @property
    def sequence_config(self) -> SequenceConfig:
        match self.app_config.root.get("sequence"):
            case SequenceConfig() as seq_cfg:
                return seq_cfg
        return SequenceConfig.model_validate({})

    @property
    def valid_apps(self) -> set[str]:
        manually_stopped = {name for name, managed in self.objects.items() if managed.type == "app" and managed.manually_stopped}
        dependency_stopped = {name for name, prerequisites in self.dependency_stopped_by.items() if prerequisites}
        return self.running_apps | self.loaded_globals | manually_stopped | self.manually_stopped_apps | dependency_stopped

    async def start(self) -> None:
        """Start the app management subsystem.

        This method:
        * Initializes admin entities
        * Initializes the dependency manager (INIT mode)
        * Loads all apps (normal mode)
        """
        if self.AD.apps_enabled:
            self.logger.debug("Starting the app management subsystem")
            await self.init_admin_entities()

            await self.check_app_updates(mode=UpdateMode.INIT)

            self.logger.debug("Loading apps")
            await self.check_app_updates()

            self.logger.info("App initialization complete")

    async def stop(self) -> None:
        """Stop the app management subsystem and all the running apps.

        * Calls :py:meth:`~.check_app_updates` with ``UpdateMode.TERMINATE``
        """
        if self.AD.apps_enabled:
            self.logger.debug("Stopping the app management subsystem")
            if self.get_managed_app_names():
                await self.check_app_updates(mode=UpdateMode.TERMINATE)
            await self.AD.events.process_event("global", {"event_type": "appd_stopped", "data": {}})
            self.logger.debug("All apps stopped")

    def _apps_in_states(self, states: Iterable[str]) -> list[tuple[str, dict]]:
        """Admin ``app.*`` entities currently in any of the states, as ``(app name, entity)`` sorted by name"""
        return sorted(
            (entity_id.removeprefix("app."), entity)
            for entity_id, entity in self.AD.state.state.get("admin", {}).items()
            if entity_id.startswith("app.") and entity.get("state") in states
        )  # fmt: skip

    def failed_apps(self) -> list[str]:
        """Names of apps that failed to initialize or load, sorted."""
        return [name for name, _ in self._apps_in_states(FAILED_STATES)]

    def initializing_apps(self) -> list[tuple[str, str]]:
        """``(app name, last_changed)`` of apps whose ``initialize()`` hasn't returned, oldest first."""
        apps = ((name, entity["last_changed"]) for name, entity in self._apps_in_states({INITIALIZING}))
        return sorted(apps, key=lambda app: app[1])

    async def set_state(self, name: str, **kwargs):
        # not a fully qualified entity name
        if not name.startswith("sensor."):
            entity_id = f"app.{name}"
        else:
            entity_id = name

        await self.AD.state.set_state("_app_management", "admin", entity_id, _silent=True, **kwargs)

    async def get_state(self, name: str, **kwargs):
        # not a fully qualified entity name
        if name.find(".") == -1:
            entity_id = f"app.{name}"
        else:
            entity_id = name

        return await self.AD.state.get_state("_app_management", "admin", entity_id, **kwargs)

    async def init_admin_entities(self):
        for app_name, cfg in self.app_config.root.items():
            match cfg:
                case AppConfig() as app_cfg:
                    await self.add_entity(
                        app_name,
                        state="loaded",
                        attributes={
                            "totalcallbacks": 0,
                            "instancecallbacks": 0,
                            "args": app_cfg.args,
                            "config_path": app_cfg.config_path,
                        },
                    )

    async def add_entity(self, name: str, state, attributes):
        # not a fully qualified entity name
        if "." not in name:
            entity_id = f"app.{name}"
        else:
            entity_id = name

        await self.AD.state.add_entity("admin", entity_id, state, attributes)

    async def remove_entity(self, name: str):
        await self.AD.state.remove_entity("admin", f"app.{name}")

    def app_cfg_rel_path(self, app_name: str) -> Path:
        """Get a Path object to the config file for the app, relative to the apps directory."""
        match self.app_config.root.get(app_name):
            case AppConfig(config_path=Path() as cfg_path):
                if cfg_path.is_relative_to(self.AD.app_dir.parent):
                    return cfg_path.relative_to(self.AD.app_dir.parent)
                return cfg_path
        raise KeyError("No config path for app %s", app_name)

    def app_module_rel_path(self, app_obj: object) -> Path:
        """Get a Path object to the module file for the app, relative to the apps directory.

        This uses the loaded python modules form the ``sys.modules`` dict."""
        match sys.modules[app_obj.__module__].__file__:
            case str(file):
                module_path = Path(file)
                if module_path.is_relative_to(self.AD.app_dir.parent):
                    return module_path.relative_to(self.AD.app_dir.parent)
                return module_path
        raise KeyError("No module path for app object %s", app_obj)

    def cached_app_module_source_exists(self, app_name: str) -> bool:
        match self.app_config.root.get(app_name):
            case AppConfig(module_name=str(module_name)):
                module = sys.modules.get(module_name)
            case _:
                return True

        if module is None:
            return True

        module_file = getattr(module, "__file__", None)
        if not isinstance(module_file, str):
            module_spec = getattr(module, "__spec__", None)
            module_file = getattr(module_spec, "origin", None)

        if not isinstance(module_file, str) or module_file in {"built-in", "frozen"}:
            return True

        return Path(module_file).is_file()

    async def init_admin_stats(self):
        # create sensors
        await self.add_entity(self.active_apps_sensor, 0, {"friendly_name": "Active Apps"})
        await self.add_entity(self.inactive_apps_sensor, 0, {"friendly_name": "Inactive Apps"})
        await self.add_entity(self.total_apps_sensor, self.configured_app_count(), {"friendly_name": "Total Apps"})

    def configured_app_count(self) -> int:
        """Count configured apps, including disabled apps but excluding global modules and sequences."""
        return sum(isinstance(cfg, AppConfig) for cfg in self.app_config.root.values())

    async def increase_active_apps(self, name: str):
        """Marks an app as active and updates the sensors for active/inactive apps."""
        if name not in self.active_apps:
            self.active_apps.add(name)

        if name in self.inactive_apps:
            self.inactive_apps.remove(name)

        await self.set_state(self.active_apps_sensor, state=len(self.active_apps))
        await self.set_state(self.inactive_apps_sensor, state=len(self.inactive_apps))

    async def increase_inactive_apps(self, name: str):
        """Marks an app as inactive and updates the sensors for active/inactive apps."""
        if name not in self.inactive_apps:
            self.inactive_apps.add(name)

        if name in self.active_apps:
            self.active_apps.remove(name)

        await self.set_state(self.active_apps_sensor, state=len(self.active_apps))
        await self.set_state(self.inactive_apps_sensor, state=len(self.inactive_apps))

    async def dump_objects(self):
        self.diag.info("--------------------------------------------------")
        self.diag.info("Objects")
        self.diag.info("--------------------------------------------------")
        for object_ in self.objects.keys():
            self.diag.info("%s: %s", object_, self.objects[object_])
        self.diag.info("--------------------------------------------------")

    def get_app(self, name: str):
        match self.objects.get(name):
            case ManagedObject(type="app", object=obj, running=True, retiring=False):
                return obj
        return None

    def get_app_info(self, name: str):
        return self.objects.get(name)

    def get_app_instance(self, name: str, id: str):
        match self.objects.get(name):
            case ManagedObject(type="app", object=obj, id=str(oid), running=True, retiring=False) if oid == id:
                return obj

    def require_app_generation(self, name: str, objectid: str) -> ManagedObject:
        self.AD.require_runtime_work()
        managed = self.objects.get(name)
        if not isinstance(managed, ManagedObject) or managed.type != "app" or managed.id != objectid or managed.retiring:
            raise RuntimeError(f"Application generation for '{name}' is no longer active")
        return managed

    def capture_app_generation(self, name: str, objectid: str | None = None) -> str:
        managed = self.objects.get(name)
        if objectid is None and isinstance(managed, ManagedObject):
            objectid = managed.id
        if objectid is None:
            raise RuntimeError(f"No active application generation exists for '{name}'")
        return self.require_app_generation(name, objectid).id

    def _new_lifecycle_operation(
        self,
        target: str,
        requested: Literal["start", "stop", "restart"],
        generation: str | None,
        *,
        config_revision: str | None = None,
        operation_id: str | None = None,
    ) -> LifecycleOperation:
        operation = LifecycleOperation(
            target=target,
            requested=requested,
            generation=generation,
            config_revision=config_revision,
            id=operation_id if operation_id is not None else uuid.uuid4().hex,
        )
        self.lifecycle_operations.append(operation)
        operation.status = "running"
        return operation

    def get_lifecycle_operation(self, operation_id: str) -> LifecycleOperation | None:
        return next(
            (operation for operation in reversed(self.lifecycle_operations) if operation.id == operation_id),
            None,
        )

    def _runtime_app_dependency_graph(self) -> dict[str, set[str]]:
        app_names = {name for name, cfg in self.app_config.root.items() if isinstance(cfg, AppConfig)}
        graph = self.dependency_manager.app_deps.dep_graph
        return {name: set(graph.get(name, set())) & app_names for name in app_names}

    def _coordinated_dependency_stops(self) -> set[str]:
        prerequisites = (
            self.manually_stopped_apps
            | {name for name, managed in self.objects.items() if managed.type == "app" and managed.manually_stopped}
            | {operation.target for operation in self.lifecycle_operations if operation.status in {"pending", "running"}}
        )
        return {name for name, stopped_by in self.dependency_stopped_by.items() if stopped_by & prerequisites}

    def _inactive_plugin_names(self) -> set[str]:
        inactive: set[str] = set()
        for name, entry in self.AD.plugins.plugin_objs.items():
            if isinstance(entry, dict) and entry.get("active", True) is False:
                plugin_name = entry.get("name")
                if isinstance(plugin_name, str):
                    inactive.add(plugin_name)
        return inactive

    def _plugin_names_for_app(self, app_name: str) -> tuple[set[str], bool]:
        """Return plugin names relevant to an app and whether evidence is sufficient."""
        evidence: set[str] = set()
        config = self.app_config.root.get(app_name)
        if isinstance(config, AppConfig):
            evidence.update(config.plugin_dependencies)

        relationships = self.runtime_dependencies.app_plugin_relationships(app_name)
        evidence.update(
            relationship.target
            for relationship in relationships
            if relationship.kind in {"observed_plugin", "declared_plugin", "legacy_namespace"}
        )

        managed = self.objects.get(app_name)
        if isinstance(managed, ManagedObject) and managed.type == "app":
            namespace = getattr(managed.object, "namespace", None)
            if isinstance(namespace, str):
                try:
                    plugin_name = self.AD.plugins.get_plugin_from_namespace(namespace)
                except (NameError, KeyError):
                    plugin_name = None
                if plugin_name is not None:
                    evidence.add(plugin_name)

        return evidence, bool(evidence)

    def get_app_dependency_status(self, app_name: str) -> dict[str, Any]:
        """Return authoritative runtime application dependency availability."""
        config = self.app_config.root.get(app_name)
        managed = self.objects.get(app_name)
        state_entity = self.AD.state.state.get("admin", {}).get(f"app.{app_name}", {})
        state = state_entity.get("state") if isinstance(state_entity, dict) else None
        if (
            not isinstance(config, AppConfig)
            or config.disable
            or app_name in self.manually_stopped_apps
            or (isinstance(managed, ManagedObject) and (managed.manually_stopped or managed.retiring))
            or self.is_app_running(app_name)
            or (isinstance(state, str) and state.endswith("_error"))
        ):
            return {"state": "not_applicable", "blocked_by": []}

        graph = self._runtime_app_dependency_graph()
        blocked_by = sorted(dependency for dependency in graph.get(app_name, set()) if not self.is_app_running(dependency))
        blocked: list[dict[str, str]] = [
            {"kind": "application", "name": dependency}
            for dependency in blocked_by
        ]
        inactive_plugins = self._inactive_plugin_names()
        plugin_names, evidence = self._plugin_names_for_app(app_name)
        if evidence:
            unavailable = sorted(plugin_names & inactive_plugins)
            blocked.extend(
                {"kind": "plugin", "name": plugin_name}
                for plugin_name in unavailable
            )
        elif inactive_plugins:
            blocked.extend(
                {"kind": "plugin", "name": plugin_name}
                for plugin_name in sorted(inactive_plugins)
            )
        return {
            "state": "blocked" if blocked else "clear",
            "blocked_by": blocked,
        }

    def get_lifecycle_impact(
        self,
        app_name: str,
        requested: Literal["start", "stop", "restart"],
    ) -> dict[str, Any]:
        """Return a revision-bound impact plan using runtime application edges only."""
        graph = self._runtime_app_dependency_graph()
        reverse = reverse_graph(graph)
        closure = find_all_dependents({app_name}, reverse) & graph.keys()
        running_dependents = {name for name in closure if self.is_app_running(name)}
        try:
            stop_order = topo_sort({name: set(reverse.get(name, set())) & running_dependents for name in running_dependents})
        except CycleError as error:
            raise LifecycleRequestRejected("conflict", "Application dependencies contain a cycle.") from error
        restore_candidates = {name for name in closure if self.dependency_stopped_by.get(name)}
        if requested == "restart":
            restore_candidates |= running_dependents

        target_config = self.app_config.root.get(app_name)
        target_blocked_by: list[str] = []
        if isinstance(target_config, AppConfig) and requested in {"start", "restart"}:
            for dependency in target_config.dependencies:
                dep_cfg = self.app_config.root.get(dependency)
                if isinstance(dep_cfg, AppConfig):
                    if dependency != app_name and not self.is_app_running(dependency):
                        target_blocked_by.append(dependency)
                elif isinstance(dep_cfg, GlobalModule):
                    if dep_cfg.module_name not in sys.modules:
                        target_blocked_by.append(dependency)
                else:
                    target_blocked_by.append(dependency)

        restore: list[str] = []
        conditional: list[dict[str, Any]] = []
        available = {name for name in graph if self.is_app_running(name)}
        if target_blocked_by:
            available.discard(app_name)
        else:
            available.add(app_name)
        try:
            restore_order = topo_sort({app: graph.get(app, set()) & restore_candidates for app in restore_candidates})
        except CycleError as error:
            raise LifecycleRequestRejected("conflict", "Application dependencies contain a cycle.") from error
        for name in restore_order:
            if self.is_app_running(name) and requested != "restart":
                continue
            config = self.app_config.root.get(name)
            managed = self.objects.get(name)
            blocked_by: list[str] = []
            if isinstance(config, AppConfig) and config.disable:
                blocked_by.append("disabled")
            if name in self.manually_stopped_apps or (isinstance(managed, ManagedObject) and managed.manually_stopped):
                blocked_by.append("manually_stopped")
            if isinstance(config, AppConfig):
                blocked_by.extend(dependency for dependency in sorted(graph.get(name, set())) if dependency not in available)
            if blocked_by:
                conditional.append({"app": name, "blocked_by": blocked_by})
            else:
                restore.append(name)
                available.add(name)

        relevant = {app_name} | closure
        relevant.update({dependency for name in relevant for dependency in graph.get(name, set())})
        app_states = {
            name: {
                "config_revision": (config._lifecycle_revision if isinstance(config := self.app_config.root.get(name), AppConfig) else None),
                "generation": (managed.id if isinstance(managed := self.objects.get(name), ManagedObject) else None),
                "running": self.is_app_running(name),
                "retiring": bool(isinstance(managed := self.objects.get(name), ManagedObject) and managed.retiring),
                "manually_stopped": bool(name in self.manually_stopped_apps or (isinstance(managed := self.objects.get(name), ManagedObject) and managed.manually_stopped)),
                "disabled": bool(isinstance(config := self.app_config.root.get(name), AppConfig) and config.disable),
                "dependency_stopped_by": sorted(self.dependency_stopped_by.get(name, set())),
            }
            for name in sorted(relevant)
        }
        snapshot = {
            "target": app_name,
            "requested": requested,
            "graph": {name: sorted(graph.get(name, set())) for name in sorted(relevant)},
            "apps": app_states,
        }
        revision = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {
            "impact_revision": revision,
            "to_stop": stop_order if requested in {"stop", "restart"} else [],
            "to_restore": restore if requested in {"start", "restart"} else [],
            "conditional_restore": conditional if requested in {"start", "restart"} else [],
            "target_blocked_by": sorted(target_blocked_by),
            "_app_snapshot": app_states,
        }

    def _validate_lifecycle_request(
        self,
        app_name: str,
        requested: Literal["start", "stop", "restart"],
        generation: str | None,
        config_revision: str,
        *,
        operation_id: str | None = None,
        ignore_operation_ids: set[str] | None = None,
        impact_revision: str | None = None,
        validate_impact: bool = True,
    ) -> None:
        if self.AD.stopping:
            raise LifecycleRequestRejected("conflict", "The AppDaemon runtime is shutting down.")
        config = self.app_config.root.get(app_name)
        if not isinstance(config, AppConfig):
            raise LifecycleRequestRejected("not_found", "The configured application is unavailable.")
        if config._lifecycle_revision != config_revision:
            raise LifecycleRequestRejected("stale", "Application configuration changed.")
        managed = self.objects.get(app_name)
        current_generation = managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None
        if current_generation != generation:
            raise LifecycleRequestRejected("stale", "Application execution changed.")
        if managed is not None and (not isinstance(managed, ManagedObject) or managed.type != "app"):
            raise LifecycleRequestRejected("conflict", "Another managed object owns this application name.")
        if requested in {"start", "restart"} and config.disable:
            raise LifecycleRequestRejected("conflict", "The application is disabled in configuration.")
        if requested == "start":
            if isinstance(managed, ManagedObject) and (managed.running or managed.retiring):
                raise LifecycleRequestRejected("conflict", "The application is already running or retiring.")
        elif not isinstance(managed, ManagedObject) or not managed.running or managed.retiring:
            raise LifecycleRequestRejected("conflict", "The application is not available for this operation.")
        impact = self.get_lifecycle_impact(app_name, requested)
        if requested in {"start", "restart"} and impact["target_blocked_by"]:
            raise LifecycleRequestRejected(
                "conflict",
                "Application prerequisites are unavailable.",
            )
        if validate_impact:
            if impact_revision is not None and impact_revision != impact["impact_revision"]:
                raise LifecycleRequestRejected("stale", "Application dependency impact changed.")
            if impact_revision is None and (impact["to_stop"] or impact["to_restore"] or impact["conditional_restore"]):
                raise LifecycleRequestRejected("conflict", "A current dependency impact confirmation is required.")
        impacted_apps = set(impact["to_stop"]) | set(impact["to_restore"])
        for impacted_app in impacted_apps:
            if impacted_app in self._scanner_reserved_apps:
                raise LifecycleRequestRejected("conflict", "An affected application is reserved by an update.")
            lock = self._app_transition_locks.get(impacted_app)
            if lock is not None and lock.locked():
                raise LifecycleRequestRejected("conflict", "An affected application is transitioning.")
            if any(
                active.target == impacted_app and active.id != operation_id and active.id not in (ignore_operation_ids or set()) and active.status in {"pending", "running"}
                for active in self.lifecycle_operations
            ):
                raise LifecycleRequestRejected("conflict", "An affected application has another lifecycle operation.")
        if app_name in self._scanner_reserved_apps:
            raise LifecycleRequestRejected("conflict", "The application is reserved by an update.")
        lock = self._app_transition_locks.get(app_name)
        if lock is not None and lock.locked():
            raise LifecycleRequestRejected("conflict", "Another lifecycle transition is active.")
        if any(
            operation.target == app_name and operation.id != operation_id and operation.id not in (ignore_operation_ids or set()) and operation.status in {"pending", "running"}
            for operation in self.lifecycle_operations
        ):
            raise LifecycleRequestRejected("conflict", "Another lifecycle operation is active.")

    async def _run_lifecycle_transition(
        self,
        app_name: str,
        requested: Literal["start", "stop", "restart"],
        *,
        generation: str | None,
        config_revision: str | None,
        parent_operation_id: str,
        delete: bool = False,
        manual_stop: bool | None = None,
        validate_request: bool = False,
        reservation: asyncio.Event | None = None,
    ) -> LifecycleOperation:
        operation = LifecycleOperation(
            target=app_name,
            requested=requested,
            generation=generation,
            config_revision=config_revision,
            status="running",
        )
        if requested == "stop":
            await self.stop_app(
                app_name,
                delete=delete,
                operation=operation,
                expected_generation=generation,
                expected_config_revision=config_revision,
                manual_stop=manual_stop,
            )
        else:
            await self._start_configured_app(
                app_name,
                restart=requested == "restart",
                operation=operation,
                expected_generation=generation,
                expected_config_revision=config_revision,
                validate_request=validate_request,
                parent_operation_id=parent_operation_id,
                reservation=reservation,
            )
        return operation

    @staticmethod
    def _effect_status(operation: LifecycleOperation) -> Literal["succeeded", "failed", "blocked"]:
        if operation.status == "succeeded":
            return "succeeded"
        if operation.status in {"blocked", "conflict", "stale", "cancelled"}:
            return "blocked"
        return "failed"

    def _record_lifecycle_effect(
        self,
        operation: LifecycleOperation,
        app_name: str,
        requested: Literal["start", "stop"],
        transition: LifecycleOperation,
    ) -> None:
        operation.effects.append(
            LifecycleEffect(
                app=app_name,
                requested=requested,
                status=self._effect_status(transition),
                diagnostic=transition.diagnostic,
            )
        )

    async def _execute_lifecycle_plan(
        self,
        operation: LifecycleOperation,
        *,
        generation: str | None,
        config_revision: str,
        impact_revision: str | None,
        origin: str,
        reservation: asyncio.Event | None = None,
        validate_request: bool = True,
    ) -> None:
        app_name = operation.target
        requested = operation.requested
        operation.status = "running"
        self.logger.info(
            "Administrative application %s requested for '%s' via %s",
            requested,
            app_name,
            origin[:80],
        )
        plan = self.get_lifecycle_impact(app_name, requested)
        if impact_revision is not None and impact_revision != plan["impact_revision"]:
            raise LifecycleRequestRejected("stale", "Application dependency impact changed.")
        config = self.app_config.root.get(app_name)
        managed = self.objects.get(app_name)
        current_generation = managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None
        if not isinstance(config, AppConfig) or config._lifecycle_revision != config_revision or current_generation != generation:
            raise LifecycleRequestRejected("stale", "Application identity changed.")
        if requested in {"start", "restart"} and plan["target_blocked_by"]:
            raise LifecycleRequestRejected(
                "conflict",
                "Application prerequisites are unavailable.",
            )

        app_snapshot = plan["_app_snapshot"]
        transitioned: list[str] = []
        for dependent in plan["to_stop"]:
            if reservation is not None and reservation.is_set():
                operation.status = "partial" if transitioned else "cancelled"
                return
            expected = app_snapshot[dependent]
            config = self.app_config.root.get(dependent)
            managed = self.objects.get(dependent)
            if not isinstance(config, AppConfig) or config._lifecycle_revision != expected["config_revision"]:
                raise LifecycleRequestRejected("stale", "An affected application configuration changed.")
            if not self.is_app_running(dependent):
                if expected["running"] and isinstance(managed, ManagedObject) and managed.manually_stopped:
                    continue
                if expected["running"]:
                    continue
                raise LifecycleRequestRejected("stale", "An affected application started after confirmation.")
            if not expected["running"] or not isinstance(managed, ManagedObject) or managed.id != expected["generation"]:
                raise LifecycleRequestRejected("stale", "An affected application execution changed.")
            self.logger.info(
                "Stopping dependent app '%s' because prerequisite '%s' is unavailable",
                dependent,
                app_name,
            )
            transition = await self._run_lifecycle_transition(
                dependent,
                "stop",
                generation=managed.id,
                config_revision=config._lifecycle_revision,
                parent_operation_id=operation.id,
                delete=True,
                manual_stop=False,
            )
            self._record_lifecycle_effect(operation, dependent, "stop", transition)
            if transition.status != "succeeded":
                operation.status = "partial" if transitioned else transition.status
                operation.diagnostic = transition.diagnostic or "DependentStopFailed"
                return
            self.dependency_stopped_by.setdefault(dependent, set()).add(app_name)
            transitioned.append(dependent)

        if reservation is not None and reservation.is_set():
            operation.status = "partial" if transitioned else "cancelled"
            return

        if requested in {"stop", "restart"}:
            remaining = self.get_lifecycle_impact(app_name, requested)["to_stop"]
            if remaining:
                for dependent in remaining:
                    operation.effects.append(
                        LifecycleEffect(
                            app=dependent,
                            requested="stop",
                            status="blocked",
                            diagnostic="DependencyImpactChanged",
                        )
                    )
                operation.status = "partial" if transitioned else "conflict"
                operation.diagnostic = "DependencyImpactChanged"
                return

        config = self.app_config.root.get(app_name)
        managed = self.objects.get(app_name)
        current_generation = managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None
        if not isinstance(config, AppConfig) or config._lifecycle_revision != config_revision or current_generation != generation:
            raise LifecycleRequestRejected("stale", "Application identity changed.")

        primary = await self._run_lifecycle_transition(
            app_name,
            requested,
            generation=generation,
            config_revision=config_revision,
            parent_operation_id=operation.id,
            delete=requested == "restart",
            manual_stop=requested == "stop",
            validate_request=validate_request,
            reservation=reservation,
        )
        self._record_lifecycle_effect(
            operation,
            app_name,
            "stop" if requested == "stop" else "start",
            primary,
        )
        if primary.status != "succeeded":
            operation.status = "partial" if transitioned else primary.status
            operation.diagnostic = primary.diagnostic
            return
        operation.result_generation = primary.result_generation

        if requested == "stop":
            operation.status = "succeeded"
            return

        for item in plan["conditional_restore"]:
            blocked_by = item["blocked_by"]
            unavailable_dependencies = [dependency for dependency in blocked_by if dependency not in {"disabled", "manually_stopped"}]
            operation.effects.append(
                LifecycleEffect(
                    item["app"],
                    "start",
                    "blocked",
                    "DependenciesUnavailable" if unavailable_dependencies else "NotEligible",
                )
            )
            if unavailable_dependencies:
                self.logger.warning(
                    "App '%s' was not restored after prerequisite '%s' became available; prerequisites remain unavailable: %s",
                    item["app"],
                    app_name,
                    unavailable_dependencies,
                )
                operation.status = "partial"

        for dependent in plan["to_restore"]:
            if reservation is not None and reservation.is_set():
                operation.status = "partial"
                return
            expected = app_snapshot.get(dependent)
            config = self.app_config.root.get(dependent)
            managed = self.objects.get(dependent)
            if expected is None or not isinstance(config, AppConfig) or config._lifecycle_revision != expected["config_revision"]:
                operation.effects.append(LifecycleEffect(dependent, "start", "blocked", "AffectedApplicationChanged"))
                operation.status = "partial"
                continue
            if config.disable or dependent in self.manually_stopped_apps or (isinstance(managed, ManagedObject) and managed.manually_stopped):
                operation.effects.append(LifecycleEffect(dependent, "start", "blocked", "NotEligible"))
                continue
            if any(not self.is_app_running(dep) for dep in config.dependencies if dep != app_name):
                operation.effects.append(LifecycleEffect(dependent, "start", "blocked", "DependencyUnavailable"))
                operation.status = "partial"
                continue
            self.logger.info(
                "Restoring app '%s' after prerequisite '%s' became available",
                dependent,
                app_name,
            )
            transition = await self._run_lifecycle_transition(
                dependent,
                "start",
                generation=None if expected["running"] else expected["generation"],
                config_revision=config._lifecycle_revision,
                parent_operation_id=operation.id,
            )
            self._record_lifecycle_effect(operation, dependent, "start", transition)
            if transition.status == "succeeded":
                self.dependency_stopped_by.pop(dependent, None)
            else:
                operation.status = "partial"
                operation.diagnostic = transition.diagnostic or "DependentRestoreFailed"

        if operation.status == "running":
            operation.status = "succeeded"

    async def submit_lifecycle_operation(
        self,
        app_name: str,
        requested: Literal["start", "stop", "restart"],
        generation: str | None,
        config_revision: str,
        operation_id: str,
        *,
        impact_revision: str | None = None,
        origin: str = "administrative request",
        reservation: asyncio.Event | None = None,
        before_execute: Callable[[], Awaitable[None]],
        on_accepted: Callable[[], Awaitable[None]],
        on_complete: Callable[[LifecycleOperation], Awaitable[None]],
    ) -> LifecycleOperation:
        existing = self.get_lifecycle_operation(operation_id)
        if existing is not None:
            if existing.target == app_name and existing.requested == requested and existing.generation == generation and existing.config_revision == config_revision:
                return existing
            raise LifecycleRequestRejected("conflict", "The operation identifier is already in use.")
        self._validate_lifecycle_request(
            app_name,
            requested,
            generation,
            config_revision,
            impact_revision=impact_revision,
        )
        operation = self._new_lifecycle_operation(
            app_name,
            requested,
            generation,
            config_revision=config_revision,
            operation_id=operation_id,
        )
        operation.status = "pending"
        await on_accepted()

        async def run() -> None:
            try:
                await before_execute()
                self._validate_lifecycle_request(
                    app_name,
                    requested,
                    generation,
                    config_revision,
                    operation_id=operation.id,
                    impact_revision=impact_revision,
                )
                await self._execute_lifecycle_plan(
                    operation,
                    generation=generation,
                    config_revision=config_revision,
                    impact_revision=impact_revision,
                    origin=origin,
                    reservation=reservation,
                )
            except LifecycleRequestRejected as error:
                self._finish_lifecycle_operation(
                    operation,
                    ("partial" if any(effect.status == "succeeded" for effect in operation.effects) else "stale" if error.code in {"not_found", "stale"} else "conflict"),
                    error,
                )
            except asyncio.CancelledError:
                self._finish_lifecycle_operation(
                    operation,
                    "partial" if any(effect.status == "succeeded" for effect in operation.effects) else "cancelled",
                )
                raise
            except Exception as error:
                self._finish_lifecycle_operation(
                    operation,
                    "partial" if any(effect.status == "succeeded" for effect in operation.effects) else "failed",
                    error,
                )
                self.logger.exception("Application lifecycle operation failed for '%s'", app_name)
            finally:
                if operation.status not in {"pending", "running"}:
                    self.logger.info(
                        "Administrative application %s for '%s' completed with status %s",
                        requested,
                        app_name,
                        operation.status,
                    )
                    try:
                        await on_complete(operation)
                    except Exception:
                        self.logger.exception("Application lifecycle audit failed for '%s'", app_name)

        self.AD.create_task(run(), name=f"application lifecycle {app_name}")
        return operation

    @staticmethod
    def _finish_lifecycle_operation(
        operation: LifecycleOperation,
        status: Literal["succeeded", "conflict", "cancelled", "failed", "partial", "blocked", "stale"],
        error: BaseException | None = None,
        result_generation: str | None = None,
    ) -> None:
        operation.status = status
        operation.diagnostic = type(error).__name__[:80] if error is not None else None
        operation.result_generation = result_generation

    def get_app_pin(self, name: str) -> bool:
        match self.objects.get(name):
            case ManagedObject(type="app", pin_app=bool(pin)):
                return pin
        return False

    def set_app_pin(self, name: str, pin: bool) -> None:
        self.objects[name].pin_app = pin

    def get_pin_thread(self, name: str) -> int | None:
        match self.objects.get(name):
            case ManagedObject(type="app", pin_app=True, pin_thread=int(pin_thread)):
                return pin_thread
        return None

    def pinned_apps(self) -> Generator[str]:
        """Returns the number of pinned apps currently managed."""
        for app_name, obj in self.objects.items():
            match obj:
                case ManagedObject(type="app", pin_app=True):
                    yield app_name

    def pinned_app_count(self) -> int:
        """Returns the number of pinned apps currently managed."""
        return len(list(self.pinned_apps()))

    def set_pin_thread(self, name: str, thread: int):
        self.objects[name].pin_thread = thread

    async def initialize_app(self, app_name: str):
        managed = self.objects.get(app_name)
        if managed is None or self.objects.get(app_name) is not managed:
            raise RuntimeError(f"Application generation for '{app_name}' is no longer current")
        app_obj = managed.object
        try:
            app_cfg = self.app_config.root.get(app_name)
        except AttributeError:
            app_cfg = None
        if isinstance(app_cfg, AppConfig):
            self.runtime_dependencies.record_declared_plugins(
                app_name,
                managed.id,
                app_cfg._lifecycle_revision,
                app_cfg.plugin_dependencies,
            )

        # Get the path that will be used for the exception
        err_path = self.app_module_rel_path(app_obj)

        try:
            init_func = app_obj.initialize
        except AttributeError:
            raise ade.NoInitializeMethod(app_obj.__class__, err_path)

        signature = inspect.signature(init_func)
        if len(signature.parameters) != 0:
            raise ade.BadInitializeMethod(app_obj.__class__, err_path, signature)

        # Call its initialize function
        if self.objects.get(app_name) is managed:
            await self.set_state(app_name, state=INITIALIZING)
        self.logger.info(f"Calling initialize() for {app_name}")
        managed.termination_complete = False
        # Tasks started here keep this context, so don't inherit it from a log callback that starts the app
        token = log_event_processing.set(None)
        try:
            if asyncio.iscoroutinefunction(init_func):
                await init_func()
            else:
                await run_in_executor(self, init_func)
        finally:
            log_event_processing.reset(token)
            self.AD.utility.record_progress()

    def validate_app_dependencies(self, app_name: str, app_cfg: AppConfig) -> None:
        dependencies = app_cfg.dependencies
        for plugin_name in app_cfg.plugin_dependencies:
            if plugin_name not in self.AD.plugins.config:
                rel_path = self.app_cfg_rel_path(app_name)
                raise ade.AppDependencyError(
                    app_name,
                    rel_path,
                    plugin_name,
                    app_cfg.dependencies,
                )
        for dep_name in dependencies:
            rel_path = self.app_cfg_rel_path(app_name)
            exc_args = (
                app_name,
                rel_path,
                dep_name,
                dependencies,
            )
            match self.app_config.root.get(dep_name):
                case AppConfig():
                    managed = self.objects.get(dep_name)
                    if not isinstance(managed, ManagedObject) or managed.type != "app" or not managed.running or managed.retiring:
                        raise ade.DependencyNotRunning(*exc_args)
                case GlobalModule() as dep_cfg:
                    if dep_cfg.module_name not in sys.modules:
                        raise ade.GlobalNotLoaded(*exc_args)
                case _:
                    raise ade.AppDependencyError(*exc_args)

    def _app_transition_lock(self, app_name: str) -> asyncio.Lock:
        return self._app_transition_locks.setdefault(app_name, asyncio.Lock())

    def _module_import_lock(self, module_name: str) -> asyncio.Lock:
        return self._module_locks.setdefault(module_name, asyncio.Lock())

    def _scanner_conflicts_with_external_operation(self, app_name: str) -> bool:
        return app_name in self._scanner_reserved_apps and _scanner_plan_snapshot.get() is None and not _lifecycle_path.get()

    async def terminate_app(
        self,
        app_name: str,
        *,
        delete: bool = True,
        manual_stop: bool | None = None,
    ) -> bool:
        lifecycle_path = _lifecycle_path.get()
        if self._scanner_conflicts_with_external_operation(app_name):
            operation = self._new_lifecycle_operation(app_name, "stop", None)
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            return False
        if app_name in lifecycle_path:
            operation = self._new_lifecycle_operation(app_name, "stop", None)
            self._finish_lifecycle_operation(operation, "conflict", LifecycleCycleError())
            self.logger.warning("Rejecting cyclic lifecycle stop for '%s'", app_name)
            return False

        if app_name in self._app_starts_in_progress:
            managed = self.objects.get(app_name)
            operation = self._new_lifecycle_operation(
                app_name,
                "stop",
                managed.id if isinstance(managed, ManagedObject) else None,
            )
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            self.logger.warning("Rejecting stop for '%s' while initialization is in progress", app_name)
            return False

        token = _lifecycle_path.set((*lifecycle_path, app_name))
        try:
            return await self._terminate_app_transition(
                app_name,
                delete=delete,
                manual_stop=manual_stop,
            )
        finally:
            _lifecycle_path.reset(token)

    async def _terminate_app_transition(
        self,
        app_name: str,
        *,
        delete: bool = True,
        manual_stop: bool | None = None,
    ) -> bool:
        managed = self.objects.get(app_name)
        if not isinstance(managed, ManagedObject) or managed.type != "app":
            return True

        was_running = managed.running
        managed.retiring = True
        if isinstance(self.app_config.root.get(app_name), AppConfig):
            if manual_stop is True or (manual_stop is None and not delete):
                self.manually_stopped_apps.add(app_name)
                managed.manually_stopped = True
                self.dependency_stopped_by.pop(app_name, None)
            if was_running and isinstance(namespace := getattr(managed.object, "namespace", None), str):
                self.last_app_namespaces[app_name] = namespace

        termination_succeeded = True
        cancelled = False
        try:
            if not managed.termination_complete and (terminate := getattr(managed.object, "terminate", None)):
                self.logger.info("Calling terminate() for '%s'", app_name)
                if asyncio.iscoroutinefunction(terminate):
                    await terminate()
                else:
                    await run_in_executor(self, terminate)

        except asyncio.CancelledError:
            termination_succeeded = False
            cancelled = True

        except TypeError:
            self.AD.threading.report_callback_sig(app_name, "terminate", terminate, {})
            termination_succeeded = False

        except Exception:
            error_logger = logging.getLogger(f"Error.{app_name}")
            error_logger.error("-" * 60)
            error_logger.error("Unexpected error running terminate() for %s", app_name)
            error_logger.error("-" * 60 + "\n" + traceback.format_exc())
            error_logger.error("-" * 60)
            if self.AD.logging.separate_error_log() is True:
                self.logger.warning(
                    "Logged an error to %s",
                    self.AD.logging.get_filename("error_log"),
                )
            termination_succeeded = False

        if termination_succeeded:
            managed.termination_complete = True
        cleanup_succeeded = True
        self.logger.debug("Cleaning up app '%s' generation %s", app_name, managed.id)
        try:
            await self._cleanup_app_resources(app_name, managed.id)
        except Exception:
            cleanup_succeeded = False
            self.logger.exception(
                "Failed to clean up app '%s' generation %s",
                app_name,
                managed.id,
            )

        succeeded = termination_succeeded and cleanup_succeeded
        if self.objects.get(app_name) is managed:
            if succeeded:
                managed.running = False
                if delete:
                    self.objects.pop(app_name, None)
                await self.increase_inactive_apps(app_name)
                await self.set_state(app_name, state="terminated")
                await self.set_state(app_name, instancecallbacks=0)
            else:
                managed.running = was_running
                await self.set_state(app_name, state="terminate_error")

        current = self.objects.get(app_name)
        if succeeded and (current is None or current is managed):
            event_data = {"event_type": "app_terminated", "data": {"app": app_name}}
            await self.AD.events.process_event("admin", event_data)
        if succeeded and not delete and current is managed:
            managed.retiring = False
        if cancelled:
            raise asyncio.CancelledError
        return succeeded

    async def _clear_app_non_http_resources(self, app_name: str, objectid: str | None = None) -> None:
        await self._cleanup_app_resources(app_name, objectid, include_http=False)

    def _cleanup_app_mqtt_subscriptions(self, app_name: str, objectid: str | None) -> None:
        if objectid is None:
            return
        self.runtime_dependencies.invalidate_generation(app_name, objectid)
        for entry in self.AD.plugins.plugin_objs.values():
            if not isinstance(entry, dict):
                continue
            plugin = entry.get("object")
            cleanup = getattr(plugin, "unsubscribe_app_generation", None)
            if callable(cleanup):
                cleanup(app_name, objectid)

    async def _cleanup_app_resources(
        self,
        app_name: str,
        objectid: str | None,
        *,
        include_http: bool = True,
    ) -> None:
        cleanups: list[tuple[str, Callable[[], Any]]] = [
            ("callbacks", lambda: self.AD.callbacks.clear_callbacks(app_name, objectid)),
            ("futures", lambda: self.AD.futures.cancel_futures(app_name, objectid)),
            ("services", lambda: self.AD.services.clear_services(app_name, objectid)),
            ("scheduler", lambda: self.AD.sched.terminate_app(app_name, objectid)),
            (
                "MQTT subscriptions",
                lambda: self._cleanup_app_mqtt_subscriptions(app_name, objectid),
            ),
        ]
        if include_http and self.AD.http is not None:
            cleanups.append(("HTTP handlers", lambda: self.AD.http.terminate_app(app_name, objectid)))

        errors: list[Exception] = []
        for resource, cleanup in cleanups:
            try:
                result = cleanup()
                if inspect.isawaitable(result):
                    await result
            except Exception as error:
                errors.append(error)
                self.logger.exception(
                    "Failed to clean up %s for app '%s' generation %s",
                    resource,
                    app_name,
                    objectid,
                )
        if errors:
            raise RuntimeError(f"Failed to clean up {len(errors)} resource type(s) for app '{app_name}'") from errors[0]

    def _reject_shutdown_operation(self, app_name: str, requested: Literal["start", "stop", "restart"]) -> bool:
        if not self.AD.stopping or (requested == "stop" and self.AD.in_shutdown_cleanup):
            return False
        managed = self.objects.get(app_name)
        operation = self._new_lifecycle_operation(app_name, requested, managed.id if isinstance(managed, ManagedObject) else None)
        self._finish_lifecycle_operation(operation, "blocked", RuntimeError("RuntimeShuttingDown"))
        self.logger.warning("Rejecting app %s for '%s' during runtime shutdown", requested, app_name)
        return True

    async def start_app(self, app_name: str, *, expected_config_revision: str | None = None) -> None:
        if self._reject_shutdown_operation(app_name, "start"):
            return
        lifecycle_path = _lifecycle_path.get()
        if self._scanner_conflicts_with_external_operation(app_name):
            operation = self._new_lifecycle_operation(
                app_name,
                "start",
                (managed.id if isinstance(managed := self.objects.get(app_name), ManagedObject) else None),
            )
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            return
        if app_name in lifecycle_path:
            managed = self.objects.get(app_name)
            operation = self._new_lifecycle_operation(
                app_name,
                "start",
                managed.id if isinstance(managed, ManagedObject) else None,
            )
            self._finish_lifecycle_operation(operation, "conflict", LifecycleCycleError())
            self.logger.warning("Rejecting cyclic lifecycle start for '%s'", app_name)
            return
        transition_lock = self._app_transition_lock(app_name)
        if transition_lock.locked():
            operation = self._new_lifecycle_operation(
                app_name,
                "start",
                (managed.id if isinstance(managed := self.objects.get(app_name), ManagedObject) else None),
            )
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            return

        async with transition_lock:
            self._app_starts_in_progress.add(app_name)
            try:
                await self._start_app_transition(
                    app_name,
                    expected_config_revision=expected_config_revision,
                )
            finally:
                self._app_starts_in_progress.discard(app_name)

    async def _start_app_transition(
        self,
        app_name: str,
        *,
        expected_config_revision: str | None = None,
    ):
        """Initializes a new object and runs the initialize function of the app.

        This does not work on global module apps because they only exist as imported modules.

        Args:
            app_name (str): Name of the app to start
        """
        if not self.AD.apps_enabled:
            return

        match self.app_config.root.get(app_name):
            case AppConfig() as app_cfg:
                requested_config = copy.deepcopy(app_cfg)
                if expected_config_revision is not None and app_cfg._lifecycle_revision != expected_config_revision:
                    raise LifecycleRequestRejected("stale", "Application configuration changed.")
                # Don't respect the disable here to enable disabled apps to be manually started
                # if app_cfg.disable:
                #     self.logger.debug(f"Skip starting disabled app: '{app_name}'")
                #     return
            case GlobalModule():
                self.logger.warning("Global modules cannot be started")
                return
            case _:
                self.logger.error("App %s not found in app_config", app_name)
                return

        # first we check if running already
        if self.is_app_running(app_name):
            self.logger.warning(f"Cannot start app {app_name}, as it is already running")
            return

        managed = self.objects.get(app_name)
        if managed is None or managed.type != "app" or managed.retiring:
            self.logger.warning("Cannot start app '%s' while its current generation is retiring", app_name)
            return

        operation = self._new_lifecycle_operation(app_name, "start", managed.id)
        lifecycle_path = _lifecycle_path.get()
        if app_name in lifecycle_path:
            self._finish_lifecycle_operation(operation, "conflict", LifecycleCycleError())
            self.logger.warning("Rejecting cyclic lifecycle start for '%s'", app_name)
            return

        plan_snapshot = _scanner_plan_snapshot.get() if not lifecycle_path else None
        if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
            self._finish_lifecycle_operation(operation, "cancelled")
            return

        dependency_validation_failed = False
        try:
            dependency_validation_failed = True
            self.validate_app_dependencies(app_name, app_cfg)
            dependency_validation_failed = False

            if self.AD.plugins.any_plugin_inactive():
                self._finish_lifecycle_operation(operation, "blocked")
                self.logger.warning("Cannot start app '%s' while a plugin is inactive", app_name)
                return

            token = _lifecycle_path.set((*lifecycle_path, app_name))
            try:
                managed.running = True
                await self.initialize_app(app_name)
                if isinstance(current_config := self.app_config.root.get(app_name), AppConfig):
                    dependency_validation_failed = True
                    self.validate_app_dependencies(app_name, current_config)
                    dependency_validation_failed = False
            finally:
                _lifecycle_path.reset(token)
        except asyncio.CancelledError:
            self._finish_lifecycle_operation(operation, "cancelled")
            try:
                await self._cleanup_app_resources(app_name, managed.id)
                if self.objects.get(app_name) is managed:
                    managed.running = False
                    await self.increase_inactive_apps(app_name)
                    await self.set_state(app_name, state=INITIALIZE_ERROR)
                    await self.set_state(app_name, instancecallbacks=0)
            except Exception as cleanup_error:
                self._finish_lifecycle_operation(operation, "failed", cleanup_error)
                raise
            raise
        except Exception as e:
            self.logger.warning(f"App '{app_name}' failed to start")
            try:
                await self._cleanup_app_resources(app_name, managed.id)
            except Exception as cleanup_error:
                self._finish_lifecycle_operation(operation, "failed", cleanup_error)
                raise
            if self.objects.get(app_name) is managed:
                managed.running = False
                await self.increase_inactive_apps(app_name)
                await self.set_state(app_name, state=INITIALIZE_ERROR)
                await self.set_state(app_name, instancecallbacks=0)
            if dependency_validation_failed and isinstance(e, ade.DependencyNotRunning):
                self._finish_lifecycle_operation(operation, "blocked", e)
                raise
            self._finish_lifecycle_operation(operation, "failed", e)
            raise ade.InitializationFail(app_name) from e
        else:
            snapshot_stale = plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot)
            if (
                self.objects.get(app_name) is not managed
                or managed.retiring
                or snapshot_stale
                or self.app_config.root.get(app_name) != requested_config
                or (
                    expected_config_revision is not None
                    and not isinstance(
                        current_config := self.app_config.root.get(app_name),
                        AppConfig,
                    )
                )
                or (expected_config_revision is not None and isinstance(current_config, AppConfig) and current_config._lifecycle_revision != expected_config_revision)
            ):
                self._finish_lifecycle_operation(operation, "cancelled")
                await self._cleanup_app_resources(app_name, managed.id)
                if self.objects.get(app_name) is managed:
                    managed.running = False
                    await self.increase_inactive_apps(app_name)
                    await self.set_state(app_name, state="cancelled")
                    await self.set_state(app_name, instancecallbacks=0)
                return
            await self.increase_active_apps(app_name)
            if self.objects.get(app_name) is not managed or managed.retiring:
                self._finish_lifecycle_operation(operation, "cancelled")
                await self._cleanup_app_resources(app_name, managed.id)
                return
            await self.set_state(app_name, state="idle")
            if self.objects.get(app_name) is not managed or managed.retiring:
                self._finish_lifecycle_operation(operation, "cancelled")
                await self._cleanup_app_resources(app_name, managed.id)
                return
            managed.running = True
            managed.manually_stopped = False
            self.manually_stopped_apps.discard(app_name)
            self.dependency_stopped_by.pop(app_name, None)
            self.last_app_namespaces.pop(app_name, None)
            self.stale_namespace_apps.discard(app_name)
            self.deferred_app_starts.discard(app_name)
            self.cancelled_app_start_seeds.discard(app_name)

            event_data = {"event_type": "app_initialized", "data": {"app": app_name}}
            await self.AD.events.process_event("admin", event_data)
            self.logger.info("App '%s' initialized", app_name)
            self._finish_lifecycle_operation(operation, "succeeded", result_generation=managed.id)

    async def stop_app(
        self,
        app_name: str,
        *,
        delete: bool = False,
        operation: LifecycleOperation | None = None,
        expected_generation: str | None = None,
        expected_config_revision: str | None = None,
        manual_stop: bool | None = None,
    ) -> bool:
        """Stops the app

        Returns:
            bool: Whether stopping was successful or not
        """
        if self.AD.stopping and not self.AD.in_shutdown_cleanup:
            self._reject_shutdown_operation(app_name, "stop")
            return False
        managed = self.objects.get(app_name)
        if operation is None:
            operation = self._new_lifecycle_operation(
                app_name,
                "stop",
                managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None,
                config_revision=expected_config_revision,
            )
        else:
            operation.status = "running"
        if self._scanner_conflicts_with_external_operation(app_name):
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            return False
        transition_lock = self._app_transition_lock(app_name)
        if transition_lock.locked():
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            return False
        async with transition_lock:
            if expected_generation is not None:
                current = self.objects.get(app_name)
                if not isinstance(current, ManagedObject) or current.type != "app" or current.id != expected_generation:
                    self._finish_lifecycle_operation(
                        operation,
                        "stale",
                        LifecycleRequestRejected("stale", "Application execution changed."),
                    )
                    return False
            if expected_config_revision is not None:
                current_config = self.app_config.root.get(app_name)
                if not isinstance(current_config, AppConfig) or current_config._lifecycle_revision != expected_config_revision:
                    self._finish_lifecycle_operation(
                        operation,
                        "stale",
                        LifecycleRequestRejected("stale", "Application configuration changed."),
                    )
                    return False
            try:
                if isinstance(self.app_config.root.get(app_name), AppConfig):
                    self.logger.info("Stopping app '%s'", app_name)
                succeeded = await self.terminate_app(
                    app_name,
                    delete=delete,
                    manual_stop=manual_stop,
                )
            except asyncio.CancelledError:
                self._finish_lifecycle_operation(operation, "cancelled")
                raise
            except Exception as error:
                self._finish_lifecycle_operation(operation, "failed", error)
                error_logger = logging.getLogger(f"Error.{app_name}")
                error_logger.error("-" * 60)
                error_logger.error("Unexpected error terminating app: %s:", app_name)
                error_logger.error("-" * 60)
                error_logger.error(traceback.format_exc())
                error_logger.error("-" * 60)
                if self.AD.logging.separate_error_log() is True:
                    self.logger.warning("Logged an error to %s", self.AD.logging.get_filename("error_log"))
                return False
            else:
                if not succeeded:
                    self._finish_lifecycle_operation(operation, "failed")
                    return False
                if not delete:
                    self.deferred_app_starts.discard(app_name)
                self.logger.info("App '%s' stopped", app_name)
                self._finish_lifecycle_operation(operation, "succeeded")
                return True

    async def restart_app(self, app: str) -> None:
        if self._reject_shutdown_operation(app, "restart"):
            return
        await self._start_configured_app(app, restart=True)

    def _reserve_app_start(self, app_name: str) -> asyncio.Event:
        reservation = asyncio.Event()
        self.pending_app_start_reservations.setdefault(app_name, set()).add(reservation)
        return reservation

    def _release_app_start(self, app_name: str, reservation: asyncio.Event) -> None:
        reservations = self.pending_app_start_reservations.get(app_name)
        if reservations is None:
            return
        reservations.discard(reservation)
        if not reservations:
            self.pending_app_start_reservations.pop(app_name, None)

    def _schedule_app_start(self, app_name: str, *, restart: bool = False) -> None:
        self._schedule_app_lifecycle(app_name, "restart" if restart else "start")

    def _schedule_app_lifecycle(
        self,
        app_name: str,
        requested: Literal["start", "stop", "restart"],
    ) -> None:
        if requested == "stop":
            reservations = self.pending_app_start_reservations.get(app_name, ())
            for reservation in reservations:
                reservation.set()

        config = self.app_config.root.get(app_name)
        if not isinstance(config, AppConfig):
            return
        managed = self.objects.get(app_name)
        operation = self._new_lifecycle_operation(
            app_name,
            requested,
            managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None,
            config_revision=config._lifecycle_revision,
        )
        operation.status = "pending"
        reservation = self._reserve_app_start(app_name) if requested in {"start", "restart"} else None

        async def run() -> None:
            try:
                plan = self.get_lifecycle_impact(app_name, requested)
                if reservation is not None and reservation.is_set():
                    self._finish_lifecycle_operation(operation, "cancelled")
                    return
                await self._execute_lifecycle_plan(
                    operation,
                    generation=operation.generation,
                    config_revision=config._lifecycle_revision,
                    impact_revision=plan["impact_revision"],
                    origin="admin app service",
                    reservation=reservation,
                    validate_request=False,
                )
            except LifecycleRequestRejected as error:
                self._finish_lifecycle_operation(
                    operation,
                    "stale" if error.code in {"not_found", "stale"} else "conflict",
                    error,
                )
            except asyncio.CancelledError:
                self._finish_lifecycle_operation(operation, "cancelled")
                raise
            except Exception as error:
                self._finish_lifecycle_operation(operation, "failed", error)
                self.logger.exception("Application lifecycle service failed for '%s'", app_name)
            finally:
                if reservation is not None:
                    self._release_app_start(app_name, reservation)

        self.AD.create_task(run(), cleanup=self.AD.in_shutdown_cleanup)

    async def _start_configured_app(
        self,
        app_name: str,
        *,
        restart: bool = False,
        reservation: asyncio.Event | None = None,
        operation: LifecycleOperation | None = None,
        expected_generation: str | None = None,
        expected_config_revision: str | None = None,
        validate_request: bool = False,
        parent_operation_id: str | None = None,
    ) -> None:
        reservation = reservation or self._reserve_app_start(app_name)
        if operation is None:
            managed = self.objects.get(app_name)
            operation = self._new_lifecycle_operation(
                app_name,
                "restart" if restart else "start",
                managed.id if isinstance(managed, ManagedObject) else None,
            )
        else:
            operation.status = "running"
        if self._scanner_conflicts_with_external_operation(app_name):
            self._finish_lifecycle_operation(operation, "conflict", LifecycleConflictError())
            self._release_app_start(app_name, reservation)
            return
        if app_name in _lifecycle_path.get():
            self._finish_lifecycle_operation(operation, "conflict", LifecycleCycleError())
            self.logger.warning("Rejecting cyclic lifecycle operation for '%s'", app_name)
            self._release_app_start(app_name, reservation)
            return
        try:
            if validate_request:
                self._validate_lifecycle_request(
                    app_name,
                    "restart" if restart else "start",
                    expected_generation,
                    expected_config_revision or "",
                    operation_id=operation.id,
                    ignore_operation_ids={parent_operation_id} if parent_operation_id else None,
                    validate_impact=False,
                )
            await self._start_configured_app_impl(
                app_name,
                restart=restart,
                reservation=reservation,
                operation=operation,
                expected_generation=expected_generation,
                expected_config_revision=expected_config_revision,
                validate_request=validate_request,
                parent_operation_id=parent_operation_id,
            )
        except LifecycleRequestRejected as error:
            self._finish_lifecycle_operation(
                operation,
                "stale" if error.code in {"not_found", "stale"} else "conflict",
                error,
            )
        except asyncio.CancelledError:
            self._finish_lifecycle_operation(operation, "cancelled")
            raise
        except Exception as error:
            self._finish_lifecycle_operation(operation, "failed", error)
            raise
        else:
            if operation.status == "running":
                if reservation.is_set():
                    self._finish_lifecycle_operation(operation, "cancelled")
                elif (managed := self.objects.get(app_name)) is not None and managed.running and not managed.retiring:
                    self._finish_lifecycle_operation(
                        operation,
                        "succeeded",
                        result_generation=managed.id,
                    )
                else:
                    self._finish_lifecycle_operation(operation, "blocked")
        finally:
            self._release_app_start(app_name, reservation)

    async def _start_configured_app_impl(
        self,
        app_name: str,
        *,
        restart: bool,
        reservation: asyncio.Event,
        operation: LifecycleOperation,
        expected_generation: str | None = None,
        expected_config_revision: str | None = None,
        validate_request: bool = False,
        parent_operation_id: str | None = None,
    ) -> None:
        # A scanner-held initializer can start an app whose object already exists.
        creation_lock = contextlib.nullcontext() if app_name in self.objects else self.check_updates_lock
        try:
            async with creation_lock:
                if reservation.is_set() or not self.AD.apps_enabled:
                    return

                if parent_operation_id is not None:
                    managed = self.objects.get(app_name)
                    current_generation = managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None
                    if current_generation != expected_generation:
                        raise LifecycleRequestRejected("stale", "Application execution changed.")
                    current_config = self.app_config.root.get(app_name)
                    if not isinstance(current_config, AppConfig) or current_config._lifecycle_revision != expected_config_revision:
                        raise LifecycleRequestRejected("stale", "Application configuration changed.")

                if validate_request:
                    self._validate_lifecycle_request(
                        app_name,
                        "restart" if restart else "start",
                        expected_generation,
                        expected_config_revision or "",
                        operation_id=operation.id,
                        ignore_operation_ids={parent_operation_id} if parent_operation_id else None,
                        validate_impact=False,
                    )

                match self.app_config.root.get(app_name):
                    case AppConfig() as app_cfg:
                        requested_config = copy.deepcopy(app_cfg)
                    case _:
                        return

                if self.AD.plugins.any_plugin_inactive():
                    self.logger.warning("Cannot start app '%s' while a plugin is inactive", app_name)
                    return

                self.validate_app_dependencies(app_name, app_cfg)

                if not self.cached_app_module_source_exists(app_name):
                    self.logger.warning("Cannot start app '%s' because its module source is missing", app_name)
                    return

                restart = restart and app_name in self.objects
                if app_name not in self.objects and not restart:
                    if await self.create_app_object(app_name) is None:
                        return
                    await self.AD.threading.assign_app_threads()

            if restart and not reservation.is_set():
                if not await self.stop_app(
                    app_name,
                    delete=True,
                    expected_generation=expected_generation,
                    expected_config_revision=expected_config_revision,
                ):
                    return

            if restart and app_name not in self.objects and not reservation.is_set():
                async with self.check_updates_lock:
                    current_config = self.app_config.root.get(app_name)
                    if current_config != requested_config or (validate_request and (not isinstance(current_config, AppConfig) or current_config._lifecycle_revision != expected_config_revision)):
                        self.logger.info("Skipping stale restart plan for '%s'", app_name)
                        self._finish_lifecycle_operation(
                            operation,
                            "stale",
                            LifecycleRequestRejected("stale", "Application configuration changed."),
                        )
                        return
                    if not self.cached_app_module_source_exists(app_name):
                        self.logger.warning("Cannot restart app '%s' because its module source is missing", app_name)
                        return
                    if await self.create_app_object(app_name) is None:
                        return
                    await self.AD.threading.assign_app_threads()

            if not reservation.is_set():
                await self.start_app(
                    app_name,
                    expected_config_revision=expected_config_revision,
                )
                if validate_request and (
                    not isinstance(
                        current_config := self.app_config.root.get(app_name),
                        AppConfig,
                    )
                    or current_config._lifecycle_revision != expected_config_revision
                ):
                    self._finish_lifecycle_operation(
                        operation,
                        "stale",
                        LifecycleRequestRejected("stale", "Application configuration changed."),
                    )
        except ade.AppDaemonException as e:
            self.logger.warning(e)
            self._finish_lifecycle_operation(operation, "failed", e)

    def get_app_debug_level(self, name: str):
        if obj := self.objects.get(name):
            logger: Logger = obj.object.logger
            return logging._levelToName[logger.getEffectiveLevel()]

    async def create_app_object(self, app_name: str) -> Any | None:
        """Instantiates an app by name and stores it in ``self.objects``.

        This does not work on global module apps.

        Args:
            app_name (str): Name of the app, as defined in a config file

        Raises:
            PinOutofRange: Caused by passing in an invalid value for pin_thread
            MissingAppClass: When there's a problem getting the class definition from the loaded module
            AppInstantiationError: When there's another, unknown error creating the class from its definition
        """

        @ade.wrap_async(self.error, self.AD.app_dir, f"'{app_name}' instantiation")
        async def safe_create(self: "AppManagement"):
            try:
                cfg = self.app_config.root[app_name]
                assert isinstance(cfg, AppConfig), f"Not an AppConfig: {cfg}"

                # as it appears in the YAML definition of the app
                module_name = cfg.module_name
                class_name = cfg.class_name

                self.logger.debug(
                    "Loading app %s using class %s from module %s",
                    app_name,
                    class_name,
                    module_name,
                )

                # Deal with the thread pinning settings
                if self.AD.config.fully_async:
                    pin_thread = None
                    should_be_pinned = False
                else:
                    should_be_pinned = cfg.pin_app if cfg.pin_app is not None else self.AD.config.pin_apps

                    if should_be_pinned:
                        await self.AD.threading.create_initial_threads()
                        if not self.AD.threading.thread_count:
                            await self.AD.threading.add_thread()

                    # This happens if you try to pin an app to a thread number that's too high
                    if should_be_pinned and cfg.pin_thread is not None:
                        if cfg.pin_thread < 0:
                            raise ade.NegativePinThread(cfg.pin_thread)
                        if cfg.pin_thread > self.AD.threading.thread_count:
                            raise ade.PinOutofRange(pin_thread=cfg.pin_thread, total_threads=self.AD.threading.thread_count)

                    # Assign a thread ID if necessary
                    if should_be_pinned and cfg.pin_thread is None:
                        counts = self.AD.threading.thread_app_counts()
                        _, min_tid = min((v, k) for k, v in counts.items())
                        pin_thread = min_tid
                    else:
                        pin_thread = cfg.pin_thread

                # This module should already be loaded and stored in sys.modules
                mod_obj = await run_in_executor(self, importlib.import_module, module_name)
                mod_name = mod_obj.__name__
                match mod_obj.__file__:
                    case str(mod_file):
                        mod_path = Path(mod_file)
                        if mod_path.is_relative_to(self.AD.app_dir.parent):
                            mod_path = mod_path.relative_to(self.AD.app_dir.parent)
                    case _:
                        mod_path = Path("<unknown>")
                mod_obj = await run_in_executor(self, importlib.import_module, module_name)

                try:
                    app_class: type[ADBase | ADAPI] = getattr(mod_obj, class_name)
                except AttributeError:
                    raise ade.MissingAppClass(app_name, mod_name, mod_path, class_name)

                new_obj = app_class(self.AD, cfg)
                assert isinstance(getattr(new_obj, "AD", None), type(self.AD)), "App objects need to have a reference to the AppDaemon object"
                assert isinstance(getattr(new_obj, "config_model", None), AppConfig), "App objects need to have a reference to their config model"

                self.objects[app_name] = ManagedObject(
                    type="app",
                    object=new_obj,
                    pin_app=should_be_pinned,
                    pin_thread=pin_thread,
                    running=False,
                    id=new_obj._managed_id,
                    module_path=mod_path,
                )

                # load the module path into app entity
                module_path = await run_in_executor(self, os.path.abspath, mod_path)
                await self.set_state(app_name, state="created", module_path=module_path)
                if should_be_pinned and pin_thread is not None:
                    thread_entity = f"thread.thread-{pin_thread}"
                    counts = self.AD.threading.thread_app_counts()
                    await self.AD.state.set_state(
                        "_threading",
                        "admin",
                        thread_entity,
                        pinned_apps=counts[pin_thread],
                    )
                return new_obj
            except Exception as exc:
                await self.set_state(app_name, state=COMPILE_ERROR)
                await self.increase_inactive_apps(app_name)
                raise ade.AppInstantiationError(app_name) from exc

        match self.app_config.root.get(app_name):
            case AppConfig(module_name=str(module_name)):
                async with self._module_import_lock(module_name):
                    return await safe_create(self)
            case _:
                return await safe_create(self)

    def get_managed_app_names(self, include_globals: bool = False, running: bool | None = None) -> set[str]:
        apps = set(
            name for name, o in self.objects.items()
            if o.type == "app" and (running is None or o.running == running)
        )  # fmt: skip
        if include_globals:
            apps |= set(
                name for name, cfg in self.app_config.root.items()
                if isinstance(cfg, GlobalModule)
            )  # fmt: skip
        return apps

    def add_plugin_object(self, name: str, object: "PluginBase") -> None:
        """Add the plugin object to the internal dictionary of ``ManagedObjects``"""
        self.objects[name] = ManagedObject(
            type="plugin",
            object=object,
            pin_app=False,
            pin_thread=None,
            running=False,
        )

    async def terminate_sequence(self, name: str) -> bool:
        """Terminate the sequence.

        Returns:
            bool: Whether the sequence was found and terminated
        """
        match self.objects.get(name):
            case ManagedObject(type="sequence"):
                del self.objects[name]
                await self.AD.callbacks.clear_callbacks(name)
                self.AD.futures.cancel_futures(name)
                return True
            case None:
                self.logger.warning("Nothing found for name '%s'", name)
            case _ as obj:
                self.logger.warning("Object found for '%s', but it's not a sequence: %s", name, obj)
        return False

    async def read_all(self, config_files: Iterable[Path] | None) -> AllAppConfig:
        config_files = config_files if config_files is not None else self.dependency_manager.app_config_files

        async def config_model_factory() -> AsyncGenerator[tuple[Path, AllAppConfig], None]:
            """Creates a generator that sets the config_path of app configs"""
            for path in sorted(config_files):

                @ade.wrap_async(self.error, self.AD.app_dir, "Reading user apps")
                async def safe_read(self: "AppManagement", path: Path) -> AllAppConfig:
                    try:
                        return await self.read_config_file(path)
                    except Exception:
                        raise ade.BadAppConfigFile(path) from None

                new_cfg = await safe_read(self, path)
                if new_cfg is None:
                    continue

                yield path, new_cfg

        combined_configs: dict[str, Any] = {}
        app_sources: dict[str, Path] = {}
        async for path, model in config_model_factory():
            for name, cfg in model.root.items():
                value = cfg.model_dump(by_alias=True, exclude_unset=True)
                if name == "global_modules":
                    combined_configs[name] = sorted(set(combined_configs.get(name, ())) | set(value))
                elif name == "sequence":
                    combined_configs.setdefault(name, {}).update(value)
                else:
                    if name in app_sources:
                        raise ade.ConfigurationConflict(f"App '{name}' is defined in both {app_sources[name]} and {path}")
                    app_sources[name] = path
                    combined_configs[name] = value

        combined = AllAppConfig.model_validate(combined_configs)
        for name, cfg in combined.root.items():
            if isinstance(cfg, AppConfig) and not cfg.disable:
                await self.add_entity(
                    name,
                    state="loaded",
                    attributes={
                        "totalcallbacks": 0,
                        "instancecallbacks": 0,
                        "args": cfg.args,
                        "config_path": cfg.config_path,
                    },
                )
        return combined

    async def check_app_config_files(self, update_actions: UpdateActions) -> dict[str, set[str]] | None:
        """Updates self.mtimes_config and self.app_config"""
        previous_rev_graph = {name: set(dependents) for name, dependents in self.dependency_manager.app_deps.rev_graph.items()}
        previous_dep_graph = self.dependency_manager.app_deps.dep_graph
        previous_config_files = self.dependency_manager.app_config_files
        previous_shadowed_files = dict(self.dependency_manager.app_deps.shadowed_config_files)
        for app_name in self.running_apps - previous_dep_graph.keys():
            if isinstance(cfg := self.app_config.root.get(app_name), AppConfig):
                previous_rev_graph.setdefault(app_name, set())
                for dependency in cfg.dependencies:
                    previous_rev_graph.setdefault(dependency, set()).add(app_name)
        # get_files_in_other_thread = executor_decorator(self.get_app_config_files)
        files = await self.get_app_config_files_async()
        try:
            with yaml_secret_context(self.AD.config._yaml_secret_context):
                self.dependency_manager.app_deps.update(files)
        except ade.AppDaemonException as exc:
            self.logger.error("Unable to update app configuration: %s", exc)
            return previous_rev_graph
        except ValidationError:
            self.logger.error("Unable to update app configuration: validation failed")
            return previous_rev_graph
        self._log_app_config_shadows(previous_shadowed_files)
        config_changed = self.config_filecheck.there_were_changes
        selected_config_files = self.dependency_manager.app_deps.candidate_config_files

        # If there were config file changes
        if config_changed:
            self.logger.debug(" Config file changes ".center(75, "="))
            self.config_filecheck.log_changes(self.logger, self.AD.app_dir)

            # Read any new/modified files into a fresh config model
            changed_files = self.config_filecheck.new | self.config_filecheck.modified
            files_to_read = (changed_files & selected_config_files) | (selected_config_files - previous_config_files)
            files_to_check = files_to_read | (self.config_filecheck.deleted & previous_config_files)
            files_to_check |= previous_config_files - selected_config_files
            config_changed = bool(files_to_read or files_to_check)
        if config_changed:
            freshly_read_cfg = await self.read_all(files_to_read)
            candidate_config = self.dependency_manager.app_deps.candidate_app_config
            candidate_sequence_config = candidate_config.root.get("sequence")
            if not isinstance(candidate_sequence_config, SequenceConfig):
                candidate_sequence_config = SequenceConfig.model_validate({})
            if "global_modules" in candidate_config.root:
                freshly_read_cfg.root["global_modules"] = candidate_config.root["global_modules"]

            # TODO: Move this behavior to the model validation step eventually
            # It has to be here for now because the files get read in multiple places
            for gm in freshly_read_cfg.global_modules():
                cfg_path = gm.config_path
                if cfg_path is not None and cfg_path.is_relative_to(self.AD.app_dir):
                    rel_path = cfg_path.relative_to(self.AD.app_dir)
                    self.logger.warning(f"Global modules are deprecated: '{gm.name}' defined in {rel_path}")

            if gm := freshly_read_cfg.root.get("global_modules"):
                gm = ", ".join(f"'{g}'" for g in gm)
                self.logger.warning(f"Global modules are deprecated: {gm}")

            current_apps = self.valid_apps
            for name, cfg in freshly_read_cfg.app_definitions():
                if isinstance(cfg, SequenceConfig):
                    continue

                if name in self.non_apps:
                    continue

                previous_cfg = self.app_config.root.get(name)
                config_modified = previous_cfg is not None and cfg.model_dump() != previous_cfg.model_dump()
                if previous_cfg is None or config_modified:
                    self.cancelled_app_start_seeds.discard(name)
                if isinstance(cfg, AppConfig) and config_modified:
                    self.stale_namespace_apps.add(name)
                    if previous_cfg is not None:
                        self.runtime_dependencies.invalidate_app(name)

                if cfg.disable:
                    if isinstance(cfg, AppConfig) and isinstance(previous_cfg, AppConfig) and not previous_cfg.disable and self.is_app_running(name):
                        self.logger.info("App config disabled: %s", name)
                        update_actions.apps.term.add(name)
                    continue

                # New config found
                if name not in current_apps:
                    if isinstance(cfg, GlobalModule):
                        self.logger.info(f"New global module: {name}[{cfg.module_name}]")
                    else:
                        if name in self.cancelled_app_start_seeds and previous_cfg is not None:
                            continue
                        self.logger.info(f"New app config: {name}")
                    update_actions.apps.init.add(name)
                else:
                    if config_modified:
                        self.logger.info("App config modified: %s", name)
                        update_actions.apps.reload.add(name)

            self._compare_sequences(update_actions, candidate_sequence_config, files_to_check)

            prev_apps_from_read_files = self.app_config.apps_from_file(files_to_check)
            deleted_apps = set(
                n for n in prev_apps_from_read_files
                if n not in freshly_read_cfg.app_names()
            )  # fmt: skip
            update_actions.apps.term |= deleted_apps
            for name in deleted_apps:
                self.app_config.root.pop(name, None)
                self.dependency_stopped_by.pop(name, None)
                self.last_app_namespaces.pop(name, None)
                self.stale_namespace_apps.discard(name)
                self.deferred_app_starts.discard(name)
                self.cancelled_app_start_seeds.discard(name)
                for stopped_apps in self.stopped_plugin_apps.values():
                    stopped_apps.discard(name)
                self.logger.info("App config deleted: %s", name)

            self.app_config.root.update(freshly_read_cfg.root)
            for special_config in ("global_modules", "sequence"):
                if special_config in candidate_config.root:
                    self.app_config.root[special_config] = candidate_config.root[special_config]
                else:
                    self.app_config.root.pop(special_config, None)
            await self.set_state(self.total_apps_sensor, state=self.configured_app_count())
            self.dependency_manager.app_deps.commit_candidate(self.app_config)
        else:
            self.dependency_manager.app_deps.restore_active_graph()

        if self.AD.plugins.any_plugin_inactive():
            self.logger.debug("Skipping init repopulation because a plugin is inactive")
        else:
            coordinated_stops = self._coordinated_dependency_stops()
            update_actions.apps.init |= {
                name for name, cfg in self.app_config.root.items()
                if name not in self.objects
                and isinstance(cfg, AppConfig)
                and not cfg.disable
                and name not in coordinated_stops
                and name not in self.cancelled_app_start_seeds
                and await self.get_state(name) != COMPILE_ERROR
            }  # fmt: skip
        return previous_rev_graph

    @executor_decorator
    def read_config_file(self, file: Path) -> AllAppConfig:
        """Reads a single YAML or TOML file into a pydantic model. This also sets the ``config_path`` attribute of any AppConfigs.

        This function is primarily used by the create/edit/remove app methods that write yaml files.
        """
        assert threading.current_thread().name.startswith("ThreadPool")
        with yaml_secret_context(self.AD.config._yaml_secret_context):
            raw_cfg = read_config_file(file, app_config=True)
        config_model = AllAppConfig.model_validate(raw_cfg)
        return config_model

    @executor_decorator
    def import_module(self, module_name: str):
        """Reads an app into memory by importing or reloading the module it needs"""
        try:
            if mod := sys.modules.get(module_name):
                self.logger.debug("Reloading '%s'", module_name)
                importlib.reload(mod)
            else:
                # this check is to skip modules that don't come from the app directory
                if not module_name.startswith("appdaemon"):
                    self.logger.debug("Importing '%s'", module_name)
                    importlib.import_module(module_name)
        except Exception as exc:
            # Try to extract the path from the exception
            path = None
            match exc:
                case ImportError(path=str(filename)):
                    path = Path(filename)
                case SyntaxError(filename=str(filename)):
                    path = Path(filename)
                case _:
                    tb = traceback.extract_tb(exc.__traceback__)
                    match tb[-1]:
                        case traceback.FrameSummary(filename=str(filename)):
                            path = Path(filename)

            # If there was a path found and it was a tracked file, mark it as bad
            match path:
                case Path() as path if path in self.dependency_manager.python_deps.files.mtimes:
                    match self.dependency_manager.python_deps.files.mtimes.get(path):
                        case float(mtime):
                            self.dependency_manager.python_deps.bad_files.add((path, mtime))

            raise exc

    @executor_decorator
    def _process_filters(self):
        for filter in self.AD.config.filters:
            input_files = self.AD.app_dir.rglob(f"*{filter.input_ext}")
            for file in input_files:
                modified = file.stat().st_mtime

                if file in self.filter_files:
                    if self.filter_files[file] < modified:
                        self.logger.info("Found modified filter file %s", file)
                        run = True
                else:
                    self.logger.info("Found new filter file %s", file)
                    run = True

                if run is True:
                    self.logger.info("Running filter on %s", file)
                    self.filter_files[file] = modified

                    # Run the filter
                    outfile = rreplace(file, filter.input_ext, filter.output_ext, 1)
                    command_line = filter.command_line.replace("$1", file)
                    command_line = command_line.replace("$2", outfile)
                    try:
                        subprocess.Popen(command_line, shell=True)
                    except Exception:
                        self.logger.error("-" * 60)
                        self.logger.error("Unexpected running filter on: %s:", file)
                        self.logger.error("-" * 60)
                        self.logger.error(traceback.format_exc())
                        self.logger.error("-" * 60)

    @staticmethod
    def check_file(file: str):
        with open(file):
            pass

    def add_to_import_path(self, path: str | Path):
        path = str(path)
        self.logger.debug("Adding directory to import path: %s", path)
        self.AD.import_path_ownership.add(path)

    def profiler_decorator(self, func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            pr = cProfile.Profile()
            pr.enable()

            try:
                return await func(*args, **kwargs)
            finally:
                pr.disable()
                s = io.StringIO()
                sortby = "cumulative"
                ps = pstats.Stats(pr, stream=s).sort_stats(sortby)
                ps.print_stats()
                self.check_app_updates_profile_stats = s.getvalue()

        return wrapper

    async def check_app_updates(
        self,
        plugin_ns: str | None = None,
        mode: UpdateMode = UpdateMode.NORMAL,
        update_actions: UpdateActions | None = None,
    ) -> None:
        """Checks the states of the Python files that define the apps, reloading when necessary.

        Called as part of :meth:`.utility_loop.Utility.loop`

        NORMAL
            Checks for changes and reloads apps as necessary.

        INIT
            Used during startup trigger processing the import paths and initializing the dependency manager.

        TERMINATE
            Adds all apps to the set to be terminated.

        RELOAD_APPS
            Adds all apps and the modules they depend on to the respective reload sets. Used by the app reload service.

        PLUGIN_FAILED
            Stops all the apps of a plugin that failed.

        PLUGIN_RESTART
            Restarts all the apps of a plugin that has started again.

        TESTING
            Testing mode, used during testing to load apps without starting them.

        Args:
            plugin_ns (str, optional): Namespace of a plugin to restart, if necessary. Defaults to None.
            mode (UpdateMode, optional): Defaults to ``UpdateMode.NORMAL``.
            update_actions (UpdateActions, optional): The update actions to perform. Defaults to None.
        """
        if not self.AD.apps_enabled:
            return
        if self.AD.stopping and (mode != UpdateMode.TERMINATE or not self.AD.in_shutdown_cleanup):
            self.logger.warning("Rejecting application scan during runtime shutdown")
            raise RuntimeError("The AppDaemon runtime is shutting down")

        match mode:
            case UpdateMode.INIT:
                await self.AD.sched.active_event.wait()

        request = ScannerRequest(plugin_ns, mode, update_actions)
        nested = _scanner_plan_snapshot.get() is not None or bool(_lifecycle_path.get())
        async with self.scan_lock:
            if self._scanner_active:
                if not nested:
                    request.completion = asyncio.get_running_loop().create_future()
                self._pending_scanner_requests.append(request)
                owner = False
            else:
                self._scanner_active = True
                owner = True

        if not owner:
            if request.completion is not None:
                await asyncio.shield(request.completion)
            return

        await self._run_scanner_requests(request)

    async def _run_scanner_requests(self, request: ScannerRequest) -> None:
        token = _scanner_plan_snapshot.set(None)
        current: ScannerRequest | None = request
        try:
            while current is not None:
                if self.AD.stopping and current.mode != UpdateMode.TERMINATE:
                    if current.completion is not None and not current.completion.done():
                        current.completion.cancel()
                    async with self.scan_lock:
                        current = self._pending_scanner_requests.popleft() if self._pending_scanner_requests else None
                        if current is None:
                            self._scanner_active = False
                    continue
                stale = False
                try:
                    stale = await self._run_app_update_pass(current)
                except asyncio.CancelledError:
                    if current.completion is not None and not current.completion.done():
                        current.completion.cancel()
                    raise
                except Exception as error:
                    if current.completion is not None and not current.completion.done():
                        current.completion.set_exception(error)
                    if current is request:
                        raise
                    self.logger.exception(
                        "Queued application scan failed for mode %s",
                        current.mode.name,
                    )
                else:
                    if stale:
                        current.update_actions = None
                        async with self.scan_lock:
                            self._pending_scanner_requests.appendleft(current)
                    elif current.completion is not None and not current.completion.done():
                        current.completion.set_result(None)

                if stale:
                    current = None
                    async with self.scan_lock:
                        if self._pending_scanner_requests:
                            current = self._pending_scanner_requests.popleft()
                    if current is None:
                        current = ScannerRequest(None, UpdateMode.NORMAL, None)
                    continue

                async with self.scan_lock:
                    current = self._pending_scanner_requests.popleft() if self._pending_scanner_requests else None
                    if current is None:
                        self._scanner_active = False
        finally:
            _scanner_plan_snapshot.reset(token)
            if self._scanner_active:
                async with self.scan_lock:
                    if self.AD.stopping:
                        keep = deque()
                        for pending in self._pending_scanner_requests:
                            if pending.mode == UpdateMode.TERMINATE:
                                keep.append(pending)
                            elif pending.completion is not None and not pending.completion.done():
                                pending.completion.cancel()
                        self._pending_scanner_requests = keep
                    if self._pending_scanner_requests:
                        next_request = self._pending_scanner_requests.popleft()
                        self.AD.create_task(self._run_scanner_requests(next_request), cleanup=self.AD.in_shutdown_cleanup)
                    else:
                        self._scanner_active = False

    async def _run_app_update_pass(self, request: ScannerRequest) -> bool:
        mode = request.mode
        plugin_ns = request.plugin_ns
        update_actions = request.update_actions or UpdateActions()
        await self._process_filters()

        match mode:
            case UpdateMode.INIT | UpdateMode.TESTING:
                await self._process_import_paths()
                if not hasattr(self, "dependency_manager"):
                    await self._init_dep_manager()
                return False
            case UpdateMode.RELOAD_APPS:
                all_apps = self.get_managed_app_names(include_globals=False, running=True)
                modules = self.dependency_manager.modules_from_apps(all_apps)
                update_actions.apps.reload |= all_apps
                update_actions.modules.reload |= modules

        snapshot = await self._capture_scanner_snapshot()
        token = _scanner_plan_snapshot.set(snapshot)
        previous_reserved_apps = self._scanner_reserved_apps
        try:
            previous_rev_graph = await self.check_app_config_files(update_actions)
            await self._handle_sequence_change(update_actions, mode)

            try:
                await self.check_app_python_files(update_actions)
            except DependencyResolutionFail as exc:
                exception_text = format_exception(exc.base_exception)
                self.logger.error("Error reading python files: %s", exception_text)
                return False

            if not await self._scanner_snapshot_is_current(snapshot):
                await self._rearm_scanner_changes(snapshot)
                return True

            expected_generations: dict[str, str | None] = snapshot.app_generations.copy()
            affected_apps = update_actions.apps.term_set | update_actions.apps.init_set
            if not self._scanner_generations_are_current(expected_generations, affected_apps):
                return True

            if mode == UpdateMode.TERMINATE:
                update_actions.modules = LoadingActions()
                running_apps = self.get_managed_app_names(include_globals=False, running=True)
                update_actions.apps = LoadingActions(term=running_apps)
                self._scanner_reserved_apps = update_actions.apps.term_set | update_actions.apps.init_set
                complete = await self._stop_apps(
                    update_actions,
                    previous_rev_graph,
                    plan_snapshot=snapshot,
                    expected_generations=expected_generations,
                )
                if not complete:
                    await self._rearm_scanner_changes(snapshot)
                return not complete

            self._scanner_reserved_apps = update_actions.apps.term_set | update_actions.apps.init_set
            reconnect_candidates = None
            retained_plugin_stops: set[str] = set()
            match mode:
                case UpdateMode.PLUGIN_FAILED:
                    retained_plugin_stops = await self._stop_plugin_apps(plugin_ns, update_actions)
                case UpdateMode.PLUGIN_RESTART:
                    reconnect_candidates = await self._start_plugin_apps(plugin_ns, update_actions)

            self._scanner_reserved_apps |= update_actions.apps.term_set | update_actions.apps.init_set

            if not await self._import_modules(update_actions, snapshot):
                await self._rearm_scanner_changes(snapshot)
                return True

            complete = await self._stop_apps(
                update_actions,
                previous_rev_graph,
                retained_plugin_stops,
                plan_snapshot=snapshot,
                expected_generations=expected_generations,
            )
            if not complete:
                await self._rearm_scanner_changes(snapshot)
                return True

            if mode == UpdateMode.TESTING and bool(update_actions.apps.init):
                self.logger.debug("Skipping starting apps in testing mode")
                return False

            complete = await self._create_and_start_apps(
                update_actions,
                mode,
                plugin_ns,
                reconnect_candidates,
                plan_snapshot=snapshot,
                expected_generations=expected_generations,
            )
            if not complete:
                await self._rearm_scanner_changes(snapshot)
            return not complete
        finally:
            self._scanner_reserved_apps = previous_reserved_apps
            _scanner_plan_snapshot.reset(token)

    async def _capture_scanner_snapshot(self) -> ScannerSnapshot:
        config_files = await self.get_app_config_files_async()
        python_files = await self.get_python_files_async()

        def capture(files: Iterable[Path]) -> dict[Path, tuple[int, int]]:
            result = {}
            for path in files:
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                result[path] = (stat.st_mtime_ns, stat.st_size)
            return result

        app_generations = {name: managed.id for name, managed in self.objects.items() if managed.type == "app"}
        return ScannerSnapshot(capture(config_files), capture(python_files), app_generations)

    def _scanner_generations_are_current(
        self,
        expected_generations: dict[str, str | None],
        app_names: Iterable[str],
    ) -> bool:
        for app_name in app_names:
            managed = self.objects.get(app_name)
            current_generation = managed.id if isinstance(managed, ManagedObject) and managed.type == "app" else None
            if current_generation != expected_generations.get(app_name):
                return False
        return True

    async def _scanner_snapshot_is_current(self, snapshot: ScannerSnapshot) -> bool:
        current = await self._capture_scanner_snapshot()
        return current.config_files == snapshot.config_files and current.python_files == snapshot.python_files

    async def _rearm_scanner_changes(self, snapshot: ScannerSnapshot) -> None:
        current = await self._capture_scanner_snapshot()
        for filecheck, previous, latest in (
            (self.config_filecheck, snapshot.config_files, current.config_files),
            (self.python_filecheck, snapshot.python_files, current.python_files),
        ):
            for path in previous.keys() - latest.keys():
                filecheck.mtimes.setdefault(path, previous[path][0] / 1_000_000_000)
            for path in latest.keys() - previous.keys():
                filecheck.mtimes.pop(path, None)
            for path in previous.keys() & latest.keys():
                if previous[path] != latest[path]:
                    filecheck.mtimes[path] = latest[path][0] / 1_000_000_000 - 1

    @executor_decorator
    def _process_import_paths(self, python_files: set[Path] | None = None, include_configured_paths: bool = True):
        """Add directories containing app modules to sys.path."""

        pre_existing_paths = set(map(Path, sys.path))

        # Always start with the app_dir
        if self.AD.app_dir not in pre_existing_paths:
            self.add_to_import_path(self.AD.app_dir)
            pre_existing_paths.add(self.AD.app_dir)

        match self.AD.config.import_method:
            case "default" | "expert" | None:
                # Get unique set of the absolute paths of all the subdirectories containing python files
                python_file_parents = set(
                    f.parent.resolve()
                    for f in (python_files if python_files is not None else self.get_python_files())
                )  # fmt: skip

                # Filter out any that have __init__.py files in them
                module_parents = set(
                    p for p in python_file_parents
                    if not (p / "__init__.py").exists()
                )  # fmt: skip

                #  unique set of the absolute paths of all subdirectories with a __init__.py in them
                package_dirs = set(
                    p for p in python_file_parents
                    if (p / "__init__.py").exists()
                )  # fmt: skip

                # Filter by ones whose parent directory's don't also contain an __init__.py
                top_packages_dirs = set(
                    p for p in package_dirs
                    if not (p.parent / "__init__.py").exists()
                )  # fmt: skip

                # Get the parent directories so the ones with __init__.py are importable
                package_parents = set(p.parent for p in top_packages_dirs)

                # Combine import directories. Having the list sorted will prioritize parent folders over children during import
                import_dirs = (module_parents | package_parents) - pre_existing_paths

                for path in sorted(import_dirs, reverse=True):
                    self.add_to_import_path(path)

                if not include_configured_paths:
                    return

                # Add any additional import paths
                for path in map(Path, self.AD.import_paths):
                    if path in import_dirs:
                        continue  # Skip if already added

                    if not path.exists():
                        self.logger.warning(f"import_path {path} does not exist - not adding to path")
                        continue

                    if not path.is_dir():
                        self.logger.warning(f"import_path {path} is not a directory - not adding to path")
                        continue

                    if not path.is_absolute():
                        path = Path(self.AD.config_dir) / path

                    self.add_to_import_path(path)
            case "legacy":
                for root, subdirs, files in os.walk(self.AD.app_dir):
                    base = os.path.basename(root)
                    valid_root = base != "__pycache__" and not base.startswith(".")
                    if valid_root and root not in sys.path:
                        self.add_to_import_path(root)

    async def _init_dep_manager(self):
        @warning_decorator(error_text="Error while creating dependency manager")
        async def safe_dep_create(self: "AppManagement"):
            try:
                python_files = await self.get_python_files_async()
                config_files = await self.get_app_config_files_async()
                with yaml_secret_context(self.AD.config._yaml_secret_context):
                    self.dependency_manager = DependencyManager(
                        python_files=python_files,
                        config_files=config_files,
                    )
                self._log_app_config_shadows()
                self.config_filecheck.mtimes = {}
                self.python_filecheck.mtimes = {}
            except ValidationError as e:
                raise ade.DependencyManagerError("Failed to create dependency manager") from e
            except ade.AppDaemonException as e:
                raise e

        await safe_dep_create(self)

    def get_python_files(self) -> set[Path]:
        """Get a set of valid Python files in the app directory.

        Valid files are ones that are readable, not inside an excluded directory, and not starting with a "." character.
        """
        assert threading.current_thread().name.startswith("ThreadPool")
        return set(
            recursive_get_files(
                base=self.AD.app_dir.resolve(),
                suffix=".py",
                exclude=set(self.AD.exclude_dirs),
            )
        )

    @executor_decorator
    def get_python_files_async(self) -> set[Path]:
        """Get a set of valid app config files in the app directory.

        Valid files are ones that are readable, not inside an excluded directory, and not starting with a "." character.
        """
        return self.get_python_files()

    def get_app_config_files(self) -> set[Path]:
        """Get a set of valid app fonfig files in the app directory.

        Valid files are ones that are readable, not inside an excluded directory, and not starting with a "." character.
        """
        return set(
            recursive_get_files(
                base=self.AD.app_dir.resolve(),
                suffix={".yaml", ".yml", ".toml"},
                exclude=set(self.AD.exclude_dirs) | {"ruff.toml", "pyproject.toml", "secrets.yaml"},
            )
        )

    @executor_decorator
    def get_app_config_files_async(self) -> set[Path]:
        """Get a set of valid app config files in the app directory.

        Valid files are ones that are readable, not inside an excluded directory, and not starting with a "." character.
        """
        assert threading.current_thread().name.startswith("ThreadPool")
        return self.get_app_config_files()

    async def check_app_python_files(self, update_actions: UpdateActions):
        """Checks the python files in the app directory. Part of self.check_app_updates sequence"""
        files = await self.get_python_files_async()
        if files - self.python_filecheck.mtimes.keys():
            await self._process_import_paths(files, include_configured_paths=False)
            importlib.invalidate_caches()
        self.dependency_manager.update_python_files(files)

        # We only need to init the modules necessary for the new apps, not reloaded ones
        new_apps = update_actions.apps.init
        app_modules = self.dependency_manager.modules_from_apps(new_apps, dependents=True)
        update_actions.modules.init |= app_modules

        if self.python_filecheck.there_were_changes:
            self.logger.debug(" Python file changes ".center(75, "="))

            if mod := self.python_filecheck.modified:
                self.logger.info("Modified Python files: %s", len(mod))
                module_names = set(get_full_module_name(f) for f in mod)
                deps = self.dependency_manager.dependent_modules(module_names)
                self.logger.debug("Dependent modules: %s", deps)
                update_actions.modules.reload |= deps

                affected = self.dependency_manager.dependent_apps(module_names)
                self.logger.info("Modification affects apps %s", affected)
                self.stale_namespace_apps |= affected
                self.cancelled_app_start_seeds.difference_update(affected)
                update_actions.apps.reload |= affected

            if deleted := self.python_filecheck.deleted:
                self.logger.info("Deleted Python files: %s", len(deleted))
                module_names = set(get_full_module_name(f) for f in deleted)
                affected = self.dependency_manager.dependent_apps(module_names)
                self.logger.info("Deletion affects apps %s", affected)
                self.stale_namespace_apps |= affected
                update_actions.apps.term |= affected
                self.deferred_app_starts.difference_update(affected)
                self._discard_plugin_app_snapshots(affected)
                self._discard_cached_modules(self.dependency_manager.dependent_modules(module_names))

            if new := self.python_filecheck.new:
                module_names = set(get_full_module_name(f) for f in new)
                affected = self.dependency_manager.dependent_apps(module_names)
                affected -= {app for app in affected if isinstance(cfg := self.app_config.root.get(app), AppConfig) and cfg.disable and not self.is_app_running(app)}
                # Apps being initialized already load their modules, unless a prior import failed.
                affected -= {app for app in affected & new_apps if await self.get_state(app) != COMPILE_ERROR}
                if affected:
                    relevant_modules = {module for module in module_names if self.dependency_manager.dependent_apps(module) & affected}
                    modules = self.dependency_manager.dependent_modules(relevant_modules)
                    self.logger.info("New Python files affect apps %s", affected)
                    self.stale_namespace_apps |= affected
                    self.cancelled_app_start_seeds.difference_update(affected)
                    update_actions.apps.reload |= affected
                    update_actions.modules.reload |= modules

    def get_namespace_apps(self, namespace: str) -> set[str]:
        return set(
            app_name
            for app_name, cfg in self.app_config.root.items()   # For each config key
            if isinstance(cfg, AppConfig) and                   # The config key is for an app
            (mo := self.objects.get(app_name)) and              # There's a valid ManagedObject
            mo.object.namespace == namespace                    # Its namespace matches
        )  # fmt: skip

    def _discard_plugin_app_snapshots(self, app_names: set[str]) -> None:
        for stopped_apps in self.stopped_plugin_apps.values():
            stopped_apps.difference_update(app_names)

    @staticmethod
    def _discard_cached_modules(module_names: Iterable[str]) -> None:
        names = set(module_names)
        cached_modules = {cached_name for cached_name in sys.modules if any(cached_name == name or cached_name.startswith(f"{name}.") for name in names)}
        for module_name in cached_modules:
            sys.modules.pop(module_name, None)
        importlib.invalidate_caches()

    def _retained_namespace_apps(self) -> set[str]:
        return {
            app_name
            for app_name in self.last_app_namespaces
            if app_name not in self.stale_namespace_apps
            and isinstance(cfg := self.app_config.root.get(app_name), AppConfig)
            and not cfg.disable
            and (app_name in self.manually_stopped_apps or (isinstance(managed := self.objects.get(app_name), ManagedObject) and managed.type == "app" and managed.manually_stopped))
        }

    def get_plugin_impact(self, plugin_name: str) -> dict[str, Any]:
        """Return conservative application impact for a plugin lifecycle operation."""
        direct: set[str] = set()
        uncertain: set[str] = set()
        try:
            namespace = self.AD.plugins.get_plugin_cfg(plugin_name).namespace
        except (KeyError, NameError):
            namespace = None

        for app_name, cfg in self.app_config.root.items():
            if not isinstance(cfg, AppConfig) or cfg.disable:
                continue
            plugin_names, evidence = self._plugin_names_for_app(app_name)
            if evidence and plugin_name in plugin_names:
                direct.add(app_name)
            elif not evidence:
                managed = self.objects.get(app_name)
                if isinstance(managed, ManagedObject) and managed.type == "app":
                    app_namespace = getattr(managed.object, "namespace", None)
                    if app_namespace is not None and app_namespace == namespace:
                        uncertain.add(app_name)

        direct |= self.runtime_dependencies.plugin_apps(plugin_name)
        direct |= uncertain
        running = {name for name in direct if self.is_app_running(name)}
        try:
            stop_order = LoadingActions(term=running).term_sort(self.dependency_manager)
        except CycleError as error:
            raise LifecycleRequestRejected("conflict", "Application dependencies contain a cycle.") from error

        return {
            "to_stop": [name for name in stop_order if self.is_app_running(name)],
            "confirmed": sorted(direct - uncertain),
            "uncertain": sorted(uncertain),
            "namespace": namespace,
        }

    async def stop_plugin_affected_apps(self, plugin_name: str) -> tuple[bool, list[str]]:
        """Stop plugin-affected apps in app-dependent-first order."""
        plan = self.get_plugin_impact(plugin_name)
        stopped: list[str] = []
        for app_name in plan["to_stop"]:
            managed = self.objects.get(app_name)
            if not isinstance(managed, ManagedObject) or not managed.running:
                continue
            successfully_stopped = await self.stop_app(app_name, delete=True, manual_stop=False)
            if not successfully_stopped:
                return False, stopped
            stopped.append(app_name)
            self.dependency_stopped_by.setdefault(app_name, set()).add(f"plugin:{plugin_name}")
        namespace = plan["namespace"]
        if isinstance(namespace, str):
            snapshot = self.stopped_plugin_apps.setdefault(namespace, set())
            snapshot.update(stopped)
            snapshot.update(plan["uncertain"])
        snapshot = self.stopped_plugin_apps.setdefault(plugin_name, set())
        snapshot.update(stopped)
        return True, stopped

    async def _stop_plugin_apps(self, plugin_ns: str | None, update_actions: UpdateActions) -> set[str]:
        """Stops the apps running in the namespace of a plugin that just failed, so they can be
        restored by :py:meth:`~_start_plugin_apps` when the plugin reconnects."""
        if plugin_ns is not None:
            self.logger.info(f"Stopping apps from namespace '{plugin_ns}' because the plugin failed")
            running_apps = self.get_namespace_apps(plugin_ns) & self.running_apps
            previously_snapshotted = set().union(*self.stopped_plugin_apps.values()) if self.stopped_plugin_apps else set()
            retained_apps = self._retained_namespace_apps()
            namespace_retained_apps = {app_name for app_name in retained_apps if self.last_app_namespaces.get(app_name) == plugin_ns}
            cached_apps = {
                app_name
                for app_name, namespace in self.last_app_namespaces.items()
                if namespace == plugin_ns and app_name not in previously_snapshotted and isinstance(self.app_config.root.get(app_name), AppConfig)
            }
            app_names = running_apps | (cached_apps - namespace_retained_apps)
            dependency_seeds = app_names | namespace_retained_apps
            snapshot = self.stopped_plugin_apps.setdefault(plugin_ns, set())
            snapshot |= app_names
            deps = self.dependency_manager.app_deps.get_dependents(dependency_seeds)
            preserved_apps = retained_apps - update_actions.apps.term_set - update_actions.apps.init_set
            update_actions.apps.term |= deps - preserved_apps
            return preserved_apps
        return set()

    async def _start_plugin_apps(self, plugin_ns: str | None, update_actions: UpdateActions) -> set[str]:
        """If a plugin ever re-connects after the initial startup, the apps that use it's plugin
        all need to be started. They should already have been stopped by the plugin disconnecting.
        The apps that belong to the plugin are determined by namespace.

        Apps whose ManagedObjects were deleted by the plugin failure are recovered from the
        snapshot recorded in _stop_plugin_apps.
        """
        if plugin_ns is not None:
            self.logger.info(f"Processing restart for plugin namespace '{plugin_ns}'")
            try:
                plugin_name = self.AD.plugins.get_plugin_from_namespace(plugin_ns)
            except (NameError, KeyError):
                plugin_name = plugin_ns
            app_names = self.get_namespace_apps(plugin_ns) & self.running_apps
            app_names |= {
                name
                for name, namespace in self.last_app_namespaces.items()
                if namespace == plugin_ns
                and isinstance(cfg := self.app_config.root.get(name), AppConfig)
                and not cfg.disable
                and name not in self.stale_namespace_apps
                and name not in self.manually_stopped_apps
                and ((managed := self.objects.get(name)) is None or (managed.type == "app" and not managed.manually_stopped))
            }
            retained_apps = self._retained_namespace_apps()
            namespace_retained_apps = {name for name in retained_apps if self.last_app_namespaces.get(name) == plugin_ns}
            app_names |= self.runtime_dependencies.plugin_apps(plugin_name)
            popped = self.stopped_plugin_apps.pop(plugin_ns, set())
            popped |= self.stopped_plugin_apps.pop(plugin_name, set())
            if popped:
                # Filter out apps whose config is gone, disabled, or not an app anymore
                app_names |= {
                    name for name in popped
                    if isinstance(cfg := self.app_config.root.get(name), AppConfig)
                    and not cfg.disable
                    and name not in self.stale_namespace_apps
                    and name not in self.manually_stopped_apps
                }  # fmt: skip
            running_namespaces = {name: getattr(managed.object, "namespace", None) for name, managed in self.objects.items() if managed.type == "app" and managed.running}
            app_names -= {name for name, namespace in running_namespaces.items() if namespace != plugin_ns}
            deps = self.dependency_manager.app_deps.get_dependents(app_names | namespace_retained_apps)
            known_apps = set(running_namespaces) | set(self.last_app_namespaces)
            known_apps |= set().union(*self.stopped_plugin_apps.values()) if self.stopped_plugin_apps else set()
            eligible_apps = (deps & (known_apps | app_names)) - retained_apps - self.cancelled_app_start_seeds
            update_actions.apps.init |= eligible_apps
            return eligible_apps
        return set()

    async def _stop_apps(
        self,
        update_actions: UpdateActions,
        previous_rev_graph: dict[str, set[str]] | None = None,
        retained_plugin_stops: set[str] | None = None,
        *,
        plan_snapshot: ScannerSnapshot | None = None,
        expected_generations: dict[str, str | None] | None = None,
    ) -> bool:
        """Terminate the apps from the update actions, including any dependent ones.

        Part of self.check_app_updates sequence
        """
        stop_order = update_actions.apps.term_sort(self.dependency_manager, previous_rev_graph)
        if retained_plugin_stops:
            stop_order = [app_name for app_name in stop_order if app_name not in retained_plugin_stops]
        indirect_stops = set(stop_order) - update_actions.apps.term_set
        if stop_order:
            self.logger.info("Stopping apps: %s", stop_order)
            if indirect_stops:
                self.logger.debug("Dependent apps: %s", indirect_stops)

        failed_to_stop = set()  # stores apps that had a problem terminating
        for app_name in stop_order:
            if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
                return False
            if expected_generations is not None and not self._scanner_generations_are_current(expected_generations, {app_name}):
                return False
            managed = self.objects.get(app_name)
            was_running = isinstance(managed, ManagedObject) and managed.type == "app" and managed.running
            if isinstance(managed, ManagedObject) and managed.manually_stopped and app_name in update_actions.apps.init_set:
                update_actions.apps.init.discard(app_name)
                update_actions.apps.reload.discard(app_name)
                self.cancelled_app_start_seeds.add(app_name)
                self.deferred_app_starts.discard(app_name)
            successfully_stopped = await self.stop_app(app_name, delete=True)
            if successfully_stopped:
                if was_running and self.manually_stopped_apps:
                    reverse = reverse_graph(self._runtime_app_dependency_graph())
                    blockers = {
                        name for name in self.manually_stopped_apps
                        if app_name in find_all_dependents({name}, reverse)
                    }
                    if blockers:
                        self.dependency_stopped_by.setdefault(app_name, set()).update(blockers)
                if expected_generations is not None:
                    if isinstance(current := self.objects.get(app_name), ManagedObject) and current.type == "app":
                        return False
                    expected_generations[app_name] = None
                self.logger.info("Stopped app '%s'", app_name)
                if app_name in indirect_stops:
                    update_actions.apps.init.add(app_name)
            else:
                failed_to_stop.add(app_name)

        if failed_to_stop:
            self.logger.debug("Removing %s apps because they failed to stop cleanly", len(failed_to_stop))
            update_actions.apps.init -= failed_to_stop
            update_actions.apps.reload -= failed_to_stop

        return True

    def _filter_running_apps(self, *trackers: Iterable[str]) -> Iterable[Iterable[str]]:
        """App names that get added to the start order indirectly may already be running."""
        for app_name in copy.copy(trackers[0]):
            match self.objects.get(app_name):
                case ManagedObject(running=True):
                    self.logger.debug("Dependent app '%s' is already running", app_name)
                    for tracker in trackers:
                        match tracker:
                            case set():
                                tracker.discard(app_name)
                            case list():
                                tracker.remove(app_name)
                            case dict():
                                tracker.pop(app_name, None)
        return trackers

    def _inactive_plugin_namespaces(self) -> set[str]:
        return {namespace for namespace, plugin in self.AD.plugins.plugin_objs.items() if not plugin.get("active", True)}

    def _blocked_app_starts(self, mode: UpdateMode, plugin_ns: str | None) -> set[str]:
        inactive_namespaces = self._inactive_plugin_namespaces()
        if not inactive_namespaces:
            return set()
        inactive_plugins = self._inactive_plugin_names()
        blocked: set[str] = set()
        for name, cfg in self.app_config.root.items():
            if not isinstance(cfg, AppConfig):
                continue
            plugin_names, evidence = self._plugin_names_for_app(name)
            if evidence:
                if plugin_names & inactive_plugins:
                    blocked.add(name)
            else:
                blocked.add(name)
        return blocked

    async def _create_and_start_apps(
        self,
        update_actions: UpdateActions,
        mode: UpdateMode,
        plugin_ns: str | None,
        reconnect_candidates: set[str] | None = None,
        *,
        plan_snapshot: ScannerSnapshot | None = None,
        expected_generations: dict[str, str | None] | None = None,
    ) -> bool:
        """Creates and starts apps that are in the init set of the update actions."""
        if failed := update_actions.apps.failed:
            self.logger.warning("Failed to start apps: %s", failed)

        enabled_apps = {name for name, cfg in self.app_config.root.items() if isinstance(cfg, AppConfig) and not cfg.disable}
        self.deferred_app_starts.intersection_update(enabled_apps)
        initially_manually_stopped = {name for name, managed in self.objects.items() if managed.type == "app" and managed.manually_stopped} | self.manually_stopped_apps
        self.deferred_app_starts.difference_update(initially_manually_stopped)
        update_actions.apps.init |= self.deferred_app_starts

        initial_inactive_namespaces = self._inactive_plugin_namespaces()
        blocked_apps = self._blocked_app_starts(mode, plugin_ns)
        manually_stopped_apps = {name for name in initially_manually_stopped if isinstance(self.app_config.root.get(name), AppConfig)}
        manual_stop_blocked = (
            find_all_dependents(
                manually_stopped_apps,
                self.dependency_manager.app_deps.rev_graph,
            )
            | manually_stopped_apps
        )
        manual_stop_blocked = {name for name in manual_stop_blocked if isinstance(self.app_config.root.get(name), AppConfig)}
        blocked_apps |= manual_stop_blocked
        blocked_apps |= self._coordinated_dependency_stops()
        self.deferred_app_starts.difference_update(manual_stop_blocked)
        eligible_apps = reconnect_candidates if self.AD.plugins.any_plugin_inactive() else None
        start_order = update_actions.apps.start_sort(
            self.dependency_manager,
            self.logger,
            blocked_apps,
            eligible_apps,
            self.running_apps,
            set(self.last_app_namespaces),
        )
        self._scanner_reserved_apps.update(start_order)
        indirect_starts = set(start_order) - update_actions.apps.init_set
        self._filter_running_apps(indirect_starts, start_order)
        requested_apps = update_actions.apps.init_set - self.running_apps
        if manually_stopped_apps:
            reverse = reverse_graph(self._runtime_app_dependency_graph())
            for prerequisite in manually_stopped_apps:
                blocked = find_all_dependents({prerequisite}, reverse) & requested_apps & enabled_apps
                blocked -= manually_stopped_apps | update_actions.apps.failed
                for app_name in blocked:
                    self.dependency_stopped_by.setdefault(app_name, set()).add(prerequisite)
        self.deferred_app_starts.update(name for name in requested_apps - set(start_order) if name in enabled_apps and name not in update_actions.apps.failed and name not in manual_stop_blocked)
        self.deferred_app_starts.difference_update(start_order)

        if not start_order:
            return True

        self.logger.info("Starting apps: %s", start_order)
        if indirect_starts:
            self.logger.debug("Dependents: %s", indirect_starts)

        for app_name in start_order.copy():
            if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
                return False
            if expected_generations is not None and not self._scanner_generations_are_current(expected_generations, {app_name}):
                return False
            match self.app_config.root.get(app_name):
                case AppConfig(disable=False):
                    if await self.create_app_object(app_name) is None:
                        update_actions.apps.failed.add(app_name)
                        start_order.remove(app_name)
                    elif expected_generations is not None:
                        expected_generations[app_name] = self.objects[app_name].id
                case GlobalModule():
                    # Global modules are not started, they are just imported
                    self.logger.debug(f"Skipping global module '{app_name}'")
                case None:
                    self.logger.warning(f"App '{app_name}' not found in app config")

        # Need to have already created the ManagedObjects for the threads to get assigned
        await self.AD.threading.assign_app_threads(log_thread_counts=True)

        # Account for failures and apps that depend on them
        failed = update_actions.apps.failed
        failed_deps = find_all_dependents(update_actions.apps.failed, self.dependency_manager.app_deps.rev_graph)
        prevented_apps = [a for a in start_order if a in failed_deps and a not in failed]
        if prevented_apps:
            self.logger.warning("Failures of other apps prevented these apps from starting: %s", prevented_apps)
        start_order = [a for a in start_order if a not in (failed | failed_deps)]

        for index, app_name in enumerate(start_order):
            match self.app_config.root.get(app_name):
                case GlobalModule(module_name=str(mod_name)):
                    assert mod_name in sys.modules, f"{mod_name} not in sys.modules"
                case AppConfig():

                    @ade.wrap_async(self.error, self.AD.app_dir, f"Failed to start '{app_name}'")
                    async def safe_start(self: "AppManagement"):
                        try:
                            await self.start_app(app_name)
                        except Exception as exc:
                            update_actions.apps.failed.add(app_name)
                            raise ade.AppStartFailure(app_name) from exc

                    if await self.get_state(app_name) != COMPILE_ERROR:
                        managed = self.objects.get(app_name)
                        if app_name in self.manually_stopped_apps or (isinstance(managed, ManagedObject) and managed.manually_stopped):
                            self.deferred_app_starts.discard(app_name)
                            continue
                        if self._inactive_plugin_namespaces() - initial_inactive_namespaces:
                            newly_manually_stopped = {name for name, stopped_app in self.objects.items() if stopped_app.type == "app" and stopped_app.manually_stopped} - initially_manually_stopped
                            cancelled_app_starts = newly_manually_stopped | find_all_dependents(
                                newly_manually_stopped,
                                self.dependency_manager.app_deps.rev_graph,
                            )
                            self.cancelled_app_start_seeds.update((cancelled_app_starts & requested_apps) - newly_manually_stopped)
                            self.deferred_app_starts.difference_update(cancelled_app_starts)
                            self.deferred_app_starts.update(
                                name
                                for name in set(start_order[index:]) & requested_apps
                                if name in enabled_apps
                                and name not in cancelled_app_starts
                                and name not in update_actions.apps.failed
                                and not (isinstance(managed := self.objects.get(name), ManagedObject) and managed.manually_stopped)
                            )
                            break
                        config = self.app_config.root.get(app_name)
                        if not isinstance(config, AppConfig):
                            continue
                        for dependency in config.dependencies:
                            if dependency in self._app_starts_in_progress and dependency not in _lifecycle_path.get():
                                async with self._app_transition_lock(dependency):
                                    pass
                        if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
                            return False
                        if expected_generations is not None and not self._scanner_generations_are_current(expected_generations, {app_name}):
                            return False
                        if self._inactive_plugin_namespaces() - initial_inactive_namespaces:
                            return False
                        managed = self.objects.get(app_name)
                        if app_name in self.manually_stopped_apps or (isinstance(managed, ManagedObject) and managed.manually_stopped):
                            self.deferred_app_starts.discard(app_name)
                            continue
                        unavailable = {
                            dependency
                            for dependency in config.dependencies
                            if isinstance(self.app_config.root.get(dependency), AppConfig)
                            and (not self.is_app_running(dependency) or dependency in self._app_starts_in_progress)
                        }
                        if unavailable:
                            self.dependency_stopped_by.setdefault(app_name, set()).update(unavailable)
                            self.logger.warning(
                                "App '%s' is blocked by unavailable prerequisites: %s",
                                app_name,
                                sorted(unavailable),
                            )
                            continue
                        await safe_start(self)
                        if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
                            return False

        return True

    async def _import_modules(
        self,
        update_actions: UpdateActions,
        plan_snapshot: ScannerSnapshot | None = None,
    ) -> bool:
        """Calls ``self.import_module`` for each module in the list

        This is what handles importing all the modules safely. If any of them fail to import, that failure is cascaded through the dependencies.
        """
        # If any apps defined with "global: true" are in the init set, they need to get added to the module list
        gm_modules = set(
            app_cfg.module_name
            for name, app_cfg in self.app_config.root.items()
            if isinstance(app_cfg, GlobalModule)
            and name in update_actions.apps.init_set
        )  # fmt: skip

        current_module_files = {get_full_module_name(path): path.resolve() for path in self.dependency_manager.python_deps.files.mtimes}

        def needs_import(module_name: str) -> bool:
            if module_name in update_actions.modules.reload:
                return True
            module = sys.modules.get(module_name)
            if module is None:
                return True
            current_file = current_module_files.get(module_name)
            loaded_file = getattr(module, "__file__", None)
            return current_file is not None and (loaded_file is None or Path(loaded_file).resolve() != current_file)

        modules = update_actions.modules.reload | {module for module in update_actions.modules.init if needs_import(module)} | {module for module in gm_modules if needs_import(module)}
        load_order = self.dependency_manager.python_sort(modules)
        if load_order:
            self.logger.debug("Determined module load order: %s", load_order)
            for module_name in load_order:
                if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
                    return False

                @ade.wrap_async(self.error, self.AD.app_dir, f"Error importing '{module_name}'")
                async def safe_import(self: "AppManagement"):
                    try:
                        await self.import_module(module_name)
                    except Exception as e:
                        dm: DependencyManager = self.dependency_manager
                        failed_modules = dm.dependent_modules(module_name)
                        failed_apps = dm.dependent_apps(module_name)
                        update_actions.modules.failed |= failed_modules
                        update_actions.apps.failed |= failed_apps
                        self.stale_namespace_apps |= failed_apps
                        self.deferred_app_starts.difference_update(failed_apps)
                        self._discard_plugin_app_snapshots(failed_apps)
                        self._discard_cached_modules(failed_modules)
                        for app_name in update_actions.apps.failed:
                            await self.set_state(app_name, state=COMPILE_ERROR)
                            await self.increase_inactive_apps(app_name)

                        # Handle this down here to avoid having to repeat all the above logic for
                        # other exceptions.
                        raise ade.FailedImport(module_name, self.AD.app_dir) from e

                async with self._module_import_lock(module_name):
                    await safe_import(self)
                if plan_snapshot is not None and not await self._scanner_snapshot_is_current(plan_snapshot):
                    return False

        return True

    def _compare_sequences(self, update_actions: UpdateActions, cfg: SequenceConfig, changed_files: Iterable[Path]):
        """Adds apps to the update actions based on sequence changes, if need be"""
        # Need to handle new, changed, and deleted sequences
        existing_sequences = set(self.sequence_config.root.keys())
        new_sequences = set(n for n in cfg.root if n not in existing_sequences)
        update_actions.sequences.init |= new_sequences
        for seq in new_sequences:
            self.logger.info(f"New sequence config: {seq}")

        # Find the apps that were previously defined by these files
        prev_apps = set(
            k for k, v in self.sequence_config.root.items()
            if v.config_path in changed_files
        )  # fmt: skip
        for app in prev_apps:
            if app not in cfg.root:
                update_actions.sequences.term.add(app)
                self.logger.info(f"Sequence config deleted: {app}")

        overlaped_sequences = set(cfg.root.keys()) & existing_sequences
        for seq_name in overlaped_sequences:
            current_seq = self.sequence_config.root[seq_name]
            new_seq = cfg.root[seq_name]
            if not deep_compare(new_seq.model_dump(), current_seq.model_dump()):
                self.logger.info(f"Sequence config modified: {seq_name}")
                update_actions.sequences.reload.add(seq_name)
                seq_eid = self.AD.sequences.normalized(seq_name)
                update_actions.apps.reload |= self.dependency_manager.app_deps.get_dependents(seq_eid)
                update_actions.apps.reload.remove(seq_eid)

    async def _handle_sequence_change(self, update_actions: UpdateActions, update_mode: UpdateMode):
        # Ensure sequences are cancelled if need be
        await self.AD.sequences.remove_sequences(update_actions.sequences.term_set)

        # Update the sequence steps in the internal sequence entity
        if update_actions.sequences.changes or update_mode == UpdateMode.INIT:
            await self.AD.sequences.update_sequence_entities(self.sequence_config)

    async def create_app(self, app: str, **app_config) -> None:
        self.AD.require_runtime_work()
        """Create an app

        Args:
            app (str): The name of the app to create.

        App Config Kwargs:
            class (str): The class name of the app to create.
            module (str): The module where the app class is located.
            write_app_file(bool, optional): Whether to write the app config to a file. Defaults to True.
            app_dir (str, optional): The directory to write the app file to, relative to the appdaemon apps directory. Defaults to "ad_apps".
            app_file (str, optional): The name of the app file to write, including extension. Defaults to "{app_name}.yaml".
        """

        match app_config:
            case {"module": str(app_module), "class": str(app_class)}:
                self.logger.info("Creating app %s (module: %s, class: %s)", app, app_module, app_class)
            case _:
                self.logger.error("Could not create app %s, as module and class is required", app)
                return

        new_config = OrderedDict()

        write_app_file: bool = app_config.pop("write_app_file", True)
        if write_app_file:
            app_directory: Path = self.AD.app_dir / app_config.pop("app_dir", "ad_apps")
            app_file: Path = app_directory / app_config.pop("app_file", f"{app}{self.AD.config.ext}")
            if app_file.exists() and app_file.is_file():
                # the file exists so there might be apps there already so read to update
                # now open the file and edit the yaml
                new_cfg = await self.read_config_file(app_file)
                new_config.update(new_cfg.model_dump(mode="python", by_alias=True))

            # now load up the new config
            new_config.update({app: app_config})
            new_config.move_to_end(app)

            try:
                # Make sure the writing doesn't get done in the MainThread
                await self.AD.loop.run_in_executor(executor=self.AD.executor, func=functools.partial(write_config_file, app_file, **new_config))
            except Exception as exc:
                raise ade.AppConfigWriteFail(app_name=app, path=app_file) from exc
            else:
                data = {
                    "event_type": "app_created",
                    "data": {"app": app, **app_config},
                }
                self.AD.create_task(self.AD.events.process_event("admin", data))
        else:
            # just update the in memory config
            app_config["name"] = app
            self.app_config.root[app] = AppConfig.model_validate(app_config)
            await self.set_state(self.total_apps_sensor, state=self.configured_app_count())
            await self.create_app_object(app)
            await self.start_app(app)
            return

    @executor_decorator
    def edit_app(self, app: str, **kwargs):
        """Used to edit an app, which is already in Yaml. It is expecting the app's name"""

        executed = True

        # now get the app's file
        app_file = self.get_app_file(app)
        if app_file is None:
            self.logger.warning("Unable to find app %s's file. Cannot edit the app", app)
            return False

        # now open the file and edit the yaml
        file_config = read_config_file(app_file, resolve_references=False)
        if file_config is None or not isinstance(app_config := file_config.get(app), dict):
            self.logger.warning("App %s is not defined directly in its config file. Cannot edit the app", app)
            return False
        file_config[app] = app_config | kwargs

        # now update the file with the new data
        try:
            write_config_file(app_file, **file_config)

            data = {
                "event_type": "app_edited",
                "data": {"app": app, **kwargs},
            }
            self.AD.loop.call_soon_threadsafe(self.AD.loop.create_task, self.AD.events.process_event("admin", data))

        except Exception:
            self.error.error("-" * 60)
            self.error.error("Unexpected error while writing to file: %s", app_file)
            self.error.error("-" * 60)
            self.error.error(traceback.format_exc())
            self.error.error("-" * 60)
            executed = False

        return executed

    def update_app(self, app: str, **kwargs):
        """
        Update the configuration of a specified app with new keyword arguments.

        Args:
            app (str): The name of the app to update.
            **kwargs: Arbitrary keyword arguments representing configuration fields to update.

        Notes:
            - Dumps the app's configuration to a dict, merges the kwargs into it, and validates the result.
            - Unlike edit_app, this method does not write to a file but updates the in-memory configuration.
            - Logs warnings if the app is not found or if validation fails.
        """
        match self.app_config.root.get(app):
            case AppConfig() as app_cfg:
                original = app_cfg.model_dump(mode="python", by_alias=True)
                updated = original | kwargs
                try:
                    self.app_config.root[app] = AppConfig.model_validate(updated)
                except ValidationError as e:
                    self.logger.warning("Failed to update app '%s': %s", app, e)
            case None:
                self.logger.warning("App '%s' not found in configuration", app)

    def enable_app(self, app: str):
        """Enable a disabled app by setting its disable flag to False."""
        self.update_app(app, disable=False)

    @contextlib.asynccontextmanager
    async def app_run_context(self, app: str, **kwargs):
        """Context manager for running an app to help during testing.

        Args:
            app (str): The name of the app to run. Must have an entry in the app_config root.
            **kwargs: Arbitrary keyword arguments representing configuration fields to temporarily update the app with.
        """
        match self.app_config.root.get(app):
            case AppConfig() as app_cfg:
                # Store the complete original configuration
                original_config = app_cfg.model_dump(mode="python", by_alias=True)
            case _:
                self.logger.warning("App '%s' not found in configuration or is not a regular app", app)
                yield
                return

        try:
            if kwargs:
                self.update_app(app, **kwargs)
                self.logger.debug("Temporarily updated app '%s' with: %s", app, kwargs)

            created_app_object = False
            if app not in self.objects:
                self.logger.debug("Creating ManagedObject for app '%s'", app)
                await self.create_app_object(app)
                await self.AD.threading.assign_app_threads()
                created_app_object = True

            await self.start_app(app)
            yield
        finally:
            await self.stop_app(app)
            try:
                self.app_config.root[app] = AppConfig.model_validate(original_config)
                self.logger.debug("Restored app '%s' to original state", app)
            except ValidationError as e:
                self.logger.warning("Failed to restore app '%s' to original state: %s", app, e)
            if created_app_object:
                self.objects.pop(app)

    @executor_decorator
    def remove_app(self, app: str, **kwargs):
        """Used to remove an app"""

        result = None
        # now get the app's file
        app_file = self.get_app_file(app)
        if app_file is None:
            self.logger.warning("Unable to find app %s's file. Cannot remove the app", app)
            return False

        # now open the file and edit the yaml
        file_config = read_config_file(app_file, resolve_references=False)
        if file_config is None or app not in file_config:
            self.logger.warning("Unable to find app %s in its config file. Cannot remove the app", app)
            return False

        # now now delete the app's config
        result = file_config.pop(app)

        # now update the file with the new data
        try:
            if len(file_config) == 0:  # meaning no more apps in file
                # delete it
                os.remove(app_file)

            else:
                write_config_file(app_file, **file_config)

            data = {
                "event_type": "app_removed",
                "data": {"app": app},
            }
            self.AD.loop.call_soon_threadsafe(self.AD.loop.create_task, self.AD.events.process_event("admin", data))

        except Exception:
            self.error.error("-" * 60)
            self.error.error("Unexpected error while writing to file: %s", app_file)
            self.error.error("-" * 60)
            self.error.error(traceback.format_exc())
            self.error.error("-" * 60)

        return result

    def get_app_file(self, app: str) -> Path | None:
        """Used to get the file an app is located"""
        match self.app_config.root.get(app):
            case AppConfig(config_path=Path() as config_path):
                return config_path
        return None

    async def manage_services(
        self,
        namespace: str,
        domain: str,
        service: Literal["start", "stop", "restart", "reload", "enable", "disable", "create", "edit", "remove"],
        app: str | None = None,
        __name: str | None = None,
        **kwargs,
    ) -> None | bool | Any:
        assert namespace == "admin" and domain == "app"
        if service not in {"reload", "create"}:
            if service == "stop":
                valid_app = app in self.get_managed_app_names(include_globals=False) or (app in self.pending_app_start_reservations and isinstance(self.app_config.root.get(app), AppConfig))
            else:
                valid_app = isinstance(self.app_config.root.get(app), AppConfig)
            if not valid_app:
                self.logger.warning("Specified app '%s' for service '%s' is not valid from %s", app, service, __name)
                return

        match (service, app):
            case ("start", str()):
                self._schedule_app_start(app)
            case ("stop", str()):
                self._schedule_app_lifecycle(app, "stop")
            case ("restart", str()):
                self._schedule_app_start(app, restart=True)
            case ("reload", _):
                self.AD.create_task(self.check_app_updates(mode=UpdateMode.RELOAD_APPS))
            case (_, str()):
                # first the check app updates needs to be stopped if on
                # mode = copy.deepcopy(self.AD.production_mode)

                # if mode is False:  # it was off
                #     self.AD.production_mode = True
                #     await self.AD.utility.sleep(0.5, timeout_ok=True)

                match service:
                    case "enable":
                        result = await self.edit_app(app, disable=False)
                    case "disable":
                        result = await self.edit_app(app, disable=True)
                    case "create":
                        result = await self.create_app(app, **kwargs)
                    case "edit":
                        result = await self.edit_app(app, **kwargs)
                    case "remove":
                        result = await self.remove_app(app, **kwargs)

                # if mode is False:  # meaning it was not in production mode
                #     await self.AD.utility.sleep(1, timeout_ok=True)
                #     self.AD.production_mode = mode

                return result
            case _:
                self.logger.warning("Invalid app service call '%s' with app '%s' from  app %s.", service, app, __name)
