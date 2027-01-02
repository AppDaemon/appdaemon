import asyncio
import contextlib
import copy
import cProfile
import functools
import importlib
import inspect
import io
import logging
import os
import pstats
import subprocess
import sys
import threading
import traceback
from collections import OrderedDict
from collections.abc import AsyncGenerator, Generator, Iterable
from functools import partial, reduce, wraps
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import ValidationError

from . import exceptions as ade
from .dependency import DependencyResolutionFail, find_all_dependents, get_full_module_name
from .dependency_manager import DependencyManager
from .models.config import AllAppConfig, AppConfig, GlobalModule
from .models.config.sequence import Sequence, SequenceConfig
from .models.internal.app_management import LoadingActions, ManagedObject, UpdateActions, UpdateMode
from .models.internal.file_check import FileCheck
from .utils.file import read_config_file, recursive_get_files, write_config_file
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
    check_updates_lock: asyncio.Lock = asyncio.Lock()

    dependency_manager: DependencyManager

    reversed_graph: dict[str, set[str]] = {}
    """Dictionary that maps full module names to sets of those that depend on them
    """

    active_apps_sensor: str = "sensor.active_apps"
    inactive_apps_sensor: str = "sensor.inactive_apps"
    total_apps_sensor: str = "sensor.total_apps"

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.logger = ad.logging.get_child(self.name)
        self.error = ad.logging.get_error()
        self.diag = ad.logging.get_diag()
        self.filter_files = {}
        self.objects = {}
        # Namespace -> apps that were stopped when the plugin failed.
        self.stopped_plugin_apps: dict[str, set[str]] = {}
        self.last_app_namespaces: dict[str, str] = {}
        self.stale_namespace_apps: set[str] = set()
        self.deferred_app_starts: set[str] = set()
        self.cancelled_app_start_seeds: set[str] = set()
        self.pending_app_start_reservations: dict[str, set[asyncio.Event]] = {}
        # Files that couldn't be used the last time config files were read
        self.rejected_config_files: set[Path] = set()

        # Add Path for adbase
        sys.path.insert(0, os.path.dirname(__file__))

        #
        # Register App Services
        #
        register = partial(
            self.AD.services.register_service,
            namespace="admin",
            domain="app",
            callback=self.manage_services
        )
        services = {
            "start", "stop", "restart", "disable",
            "enable", "reload", "create", "edit", "remove"
        }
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
        return set(
            g
            for g, cfg in self.app_config.root.items()
            if isinstance(cfg, GlobalModule) and cfg.module_name in sys.modules
        )

    @property
    def sequence_config(self) -> SequenceConfig:
        """The configured sequences, which is empty if there aren't any"""
        match self.app_config.root.get("sequence"):
            case SequenceConfig() as seq_cfg:
                return seq_cfg
        return SequenceConfig(root={})

    @property
    def valid_apps(self) -> set[str]:
        manually_stopped = {
            name for name, managed in self.objects.items()
            if managed.type == "app" and managed.manually_stopped
        }
        return self.running_apps | self.loaded_globals | manually_stopped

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
        await self.add_entity(self.total_apps_sensor, 0, {"friendly_name": "Total Apps"})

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
        if obj := self.objects.get(name):
            return obj.object

    def get_app_info(self, name: str):
        return self.objects.get(name)

    def get_app_instance(self, name: str, id: str):
        match self.objects.get(name):
            case ManagedObject(type="app", object=obj, id=str(oid), running=True) if oid == id:
                return obj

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
        assert app_name in self.objects, "Something is very wrong"
        app_obj = self.objects[app_name].object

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
        await self.set_state(app_name, state=INITIALIZING)
        self.logger.info(f"Calling initialize() for {app_name}")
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
                    if not self.is_app_running(dep_name):
                        raise ade.DependencyNotRunning(*exc_args)
                case GlobalModule() as dep_cfg:
                    if dep_cfg.module_name not in sys.modules:
                        raise ade.GlobalNotLoaded(*exc_args)
                case _:
                    raise ade.AppDependencyError(*exc_args)

    async def terminate_app(self, app_name: str, *, delete: bool = True) -> bool:
        managed = self.objects.get(app_name)
        if (
            isinstance(self.app_config.root.get(app_name), AppConfig)
            and isinstance(managed, ManagedObject)
            and managed.type == "app"
        ):
            if not delete:
                managed.manually_stopped = True
            if managed.running and isinstance(namespace := getattr(managed.object, "namespace", None), str):
                self.last_app_namespaces[app_name] = namespace

        try:
            if (obj := self.objects.get(app_name)) and (terminate := getattr(obj.object, "terminate", None)):
                self.logger.info("Calling terminate() for '%s'", app_name)
                if asyncio.iscoroutinefunction(terminate):
                    await terminate()
                else:
                    await run_in_executor(self, terminate)
            return True

        except TypeError:
            self.AD.threading.report_callback_sig(app_name, "terminate", terminate, {})
            return False

        except Exception:
            error_logger = logging.getLogger(f"Error.{app_name}")
            error_logger.error("-" * 60)
            error_logger.error("Unexpected error running terminate() for %s", app_name)
            error_logger.error("-" * 60 + '\n' + traceback.format_exc())
            error_logger.error("-" * 60)
            if self.AD.logging.separate_error_log() is True:
                self.logger.warning(
                    "Logged an error to %s",
                    self.AD.logging.get_filename("error_log"),
                )
            return False

        finally:
            self.logger.debug("Cleaning up app '%s'", app_name)
            obj = self.objects.pop(app_name, None) if delete else self.objects.get(app_name)
            if obj is not None:
                obj.running = False

            await self.increase_inactive_apps(app_name)

            await self._clear_app_non_http_resources(app_name)

            await self.set_state(app_name, state="terminated")
            await self.set_state(app_name, instancecallbacks=0)

            event_data = {"event_type": "app_terminated", "data": {"app": app_name}}

            await self.AD.events.process_event("admin", event_data)

            if self.AD.http is not None:
                await self.AD.http.terminate_app(app_name)

    async def _clear_app_non_http_resources(self, app_name: str) -> None:
        await self.AD.callbacks.clear_callbacks(app_name)
        self.AD.futures.cancel_futures(app_name)
        self.AD.services.clear_services(app_name)
        await self.AD.sched.terminate_app(app_name)

    async def start_app(self, app_name: str):
        """Initializes a new object and runs the initialize function of the app.

        This does not work on global module apps because they only exist as imported modules.

        Args:
            app_name (str): Name of the app to start
        """
        if not self.AD.apps_enabled:
            return

        match self.app_config.root.get(app_name):
            case AppConfig() as app_cfg:
                pass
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

        self.validate_app_dependencies(app_name, app_cfg)

        if self.AD.plugins.any_plugin_inactive():
            self.logger.warning("Cannot start app '%s' while a plugin is inactive", app_name)
            return

        try:
            self.objects[app_name].running = True
            await self.initialize_app(app_name)
        except Exception as e:
            self.logger.warning(f"App '{app_name}' failed to start")

            self.objects[app_name].running = False
            await self._clear_app_non_http_resources(app_name)
            if self.AD.http is not None:
                await self.AD.http.terminate_app(app_name)
            await self.increase_inactive_apps(app_name)
            await self.set_state(app_name, state=INITIALIZE_ERROR)
            await self.set_state(app_name, instancecallbacks=0)
            raise ade.InitializationFail(app_name) from e
        else:
            await self.increase_active_apps(app_name)
            await self.set_state(app_name, state="idle")
            self.objects[app_name].running = True
            self.objects[app_name].manually_stopped = False
            self.last_app_namespaces.pop(app_name, None)
            self.stale_namespace_apps.discard(app_name)
            self.deferred_app_starts.discard(app_name)
            self.cancelled_app_start_seeds.discard(app_name)

            event_data = {
                "event_type": "app_initialized",
                "data": {"app": app_name}
            }
            await self.AD.events.process_event("admin", event_data)

    async def stop_app(self, app_name: str, *, delete: bool = False) -> bool:
        """Stops the app

        Returns:
            bool: Whether stopping was successful or not
        """
        try:
            if isinstance(self.app_config.root.get(app_name), AppConfig):
                self.logger.debug("Stopping app '%s'", app_name)
            await self.terminate_app(app_name, delete=delete)
        except Exception:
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
            if not delete:
                self.deferred_app_starts.discard(app_name)
            return True

    async def restart_app(self, app: str) -> None:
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
        reservation = self._reserve_app_start(app_name)
        asyncio.create_task(self._start_configured_app(app_name, restart=restart, reservation=reservation))

    async def _start_configured_app(
        self,
        app_name: str,
        *,
        restart: bool = False,
        reservation: asyncio.Event | None = None,
    ) -> None:
        reservation = reservation or self._reserve_app_start(app_name)
        # A scanner-held initializer can start an app whose object already exists.
        creation_lock = contextlib.nullcontext() if app_name in self.objects else self.check_updates_lock
        try:
            async with creation_lock:
                if reservation.is_set() or not self.AD.apps_enabled:
                    return

                match self.app_config.root.get(app_name):
                    case AppConfig() as app_cfg:
                        pass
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
                if app_name not in self.objects:
                    if await self.create_app_object(app_name) is None:
                        return
                    await self.AD.threading.assign_app_threads()

            if restart and not reservation.is_set():
                await self.stop_app(app_name, delete=False)

            if not reservation.is_set():
                await self.start_app(app_name)
        except ade.AppDaemonException as e:
            self.logger.warning(e)
        finally:
            self._release_app_start(app_name, reservation)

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
                            raise ade.PinOutofRange(
                                pin_thread=cfg.pin_thread,
                                total_threads=self.AD.threading.thread_count
                            )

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
        self.rejected_config_files = set()

        async def config_model_factory() -> AsyncGenerator[AllAppConfig, None]:
            """Creates a generator that sets the config_path of app configs"""
            for path in config_files:

                @ade.wrap_async(self.error, self.AD.app_dir, "Reading user apps")
                async def safe_read(self: "AppManagement", path: Path) -> AllAppConfig:
                    try:
                        return await self.read_config_file(path)
                    except Exception as exc:
                        raise ade.BadAppConfigFile(path) from exc

                new_cfg = await safe_read(self, path)
                if new_cfg is None:
                    self.rejected_config_files.add(path)
                    continue

                for name, cfg in new_cfg.root.items():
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
                yield new_cfg

        def update(d1: dict, d2: dict) -> dict:
            """Internal function to log warnings if an app's name gets repeated."""
            if overlap := set(k.lower() for k in d2 if k in d1):
                # There's a special case for the sequences in order to merge them if they're defined in multiple files
                if "sequence" in overlap:
                    d1["sequence"].root.update(d2.pop("sequence").root)
                else:
                    self.logger.warning(f"Apps re-defined: {overlap}")

            return d1.update(d2) or d1

        models = [m.root async for m in config_model_factory()]
        # Each file has already been validated, so the combined config doesn't need to be validated again
        return AllAppConfig.model_construct(reduce(update, models, {}))

    async def check_app_config_files(self, update_actions: UpdateActions) -> dict[str, set[str]] | None:
        """Updates self.mtimes_config and self.app_config"""
        previous_rev_graph = {
            name: set(dependents)
            for name, dependents in self.dependency_manager.app_deps.rev_graph.items()
        }
        previous_dep_graph = self.dependency_manager.app_deps.dep_graph
        for app_name in self.running_apps - previous_dep_graph.keys():
            if isinstance(cfg := self.app_config.root.get(app_name), AppConfig):
                previous_rev_graph.setdefault(app_name, set())
                for dependency in cfg.dependencies:
                    previous_rev_graph.setdefault(dependency, set()).add(app_name)
        # get_files_in_other_thread = executor_decorator(self.get_app_config_files)
        files = await self.get_app_config_files_async()
        self.dependency_manager.app_deps.update(files)
        config_changed = self.config_filecheck.there_were_changes

        # If there were config file changes
        if config_changed:
            self.logger.debug(" Config file changes ".center(75, "="))
            self.config_filecheck.log_changes(self.logger, self.AD.app_dir)

            # Read any new/modified files into a fresh config model
            files_to_read = self.config_filecheck.new | self.config_filecheck.modified
            files_to_check = files_to_read | self.config_filecheck.deleted
            freshly_read_cfg = await self.read_all(files_to_read)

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
                if name in self.non_apps:
                    continue

                previous_cfg = self.app_config.root.get(name)
                config_modified = (
                    previous_cfg is not None
                    and cfg.model_dump() != previous_cfg.model_dump()
                )
                if previous_cfg is None or config_modified:
                    self.cancelled_app_start_seeds.discard(name)
                if isinstance(cfg, AppConfig) and config_modified:
                    self.stale_namespace_apps.add(name)

                if cfg.disable:
                    if (
                        isinstance(cfg, AppConfig)
                        and isinstance(previous_cfg, AppConfig)
                        and not previous_cfg.disable
                        and self.is_app_running(name)
                    ):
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

            prev_apps_from_read_files = self.app_config.apps_from_file(files_to_check)
            deleted_apps = set(
                n for n in prev_apps_from_read_files
                if n not in freshly_read_cfg.app_names()
            )  # fmt: skip
            update_actions.apps.term |= deleted_apps
            for name in deleted_apps:
                self.app_config.root.pop(name, None)
                self.last_app_namespaces.pop(name, None)
                self.stale_namespace_apps.discard(name)
                self.deferred_app_starts.discard(name)
                self.cancelled_app_start_seeds.discard(name)
                for stopped_apps in self.stopped_plugin_apps.values():
                    stopped_apps.discard(name)
                self.logger.info("App config deleted: %s", name)

            freshly_read_cfg.root["sequence"] = await self._merge_sequences(
                update_actions,
                freshly_read_cfg,
                # Sequences from a rejected file are kept until the file is fixed
                files_to_check - self.rejected_config_files,
            )
            self.app_config.root.update(freshly_read_cfg.root)
            self.dependency_manager.app_deps.refresh_dep_graph()

        if self.AD.plugins.any_plugin_inactive():
            self.logger.debug("Skipping init repopulation because a plugin is inactive")
        else:
            update_actions.apps.init |= {
                name for name, cfg in self.app_config.root.items()
                if name not in self.objects
                and isinstance(cfg, AppConfig)
                and not cfg.disable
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
        sys.path.insert(0, path)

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

        match mode:
            case UpdateMode.INIT:
                await self.AD.sched.active_event.wait()

        async with self.check_updates_lock:
            await self._process_filters()

            update_actions = UpdateActions() if update_actions is None else update_actions

            match mode:
                case UpdateMode.INIT | UpdateMode.TESTING:
                    await self._process_import_paths()
                    if not hasattr(self, "dependency_manager"):
                        # The dependency manager could have already been initialized in a test environment
                        await self._init_dep_manager()
                    # The sequence entities need to exist before any apps start
                    await self._handle_sequence_change(update_actions, mode)
                    return
                case UpdateMode.RELOAD_APPS:
                    all_apps = self.get_managed_app_names(include_globals=False, running=True)
                    modules = self.dependency_manager.modules_from_apps(all_apps)
                    update_actions.apps.reload |= all_apps
                    update_actions.modules.reload |= modules

            previous_rev_graph = await self.check_app_config_files(update_actions)

            await self._handle_sequence_change(update_actions, mode)

            try:
                await self.check_app_python_files(update_actions)
            except DependencyResolutionFail as exc:
                exception_text = format_exception(exc.base_exception)
                self.logger.error(f"Error reading python files: {exception_text}")
                return

            if mode == UpdateMode.TERMINATE:
                update_actions.modules = LoadingActions()
                running_apps = self.get_managed_app_names(include_globals=False, running=True)
                update_actions.apps = LoadingActions(term=running_apps)
                await self._stop_apps(update_actions, previous_rev_graph)
                return
            # else:
            # self._add_reload_apps(update_actions)
            # self._check_for_deleted_modules(update_actions)

            reconnect_candidates = None
            retained_plugin_stops: set[str] = set()
            match mode:
                case UpdateMode.PLUGIN_FAILED:
                    retained_plugin_stops = await self._stop_plugin_apps(plugin_ns, update_actions)
                case UpdateMode.PLUGIN_RESTART:
                    reconnect_candidates = await self._start_plugin_apps(plugin_ns, update_actions)

            await self._import_modules(update_actions)

            await self._stop_apps(update_actions, previous_rev_graph, retained_plugin_stops)

            if mode == UpdateMode.TESTING and bool(update_actions.apps.init):
                self.logger.debug("Skipping starting apps in testing mode")
            else:
                await self._create_and_start_apps(update_actions, mode, plugin_ns, reconnect_candidates)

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
                self.dependency_manager = DependencyManager(
                    python_files=await self.get_python_files_async(),
                    config_files=await self.get_app_config_files_async()
                )  # fmt: skip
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
                suffix={".yaml", ".toml"},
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
                affected -= {
                    app for app in affected
                    if isinstance(cfg := self.app_config.root.get(app), AppConfig)
                    and cfg.disable and not self.is_app_running(app)
                }
                # Apps being initialized already load their modules, unless a prior import failed.
                affected -= {
                    app for app in affected & new_apps
                    if await self.get_state(app) != COMPILE_ERROR
                }
                if affected:
                    relevant_modules = {
                        module for module in module_names
                        if self.dependency_manager.dependent_apps(module) & affected
                    }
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
        cached_modules = {
            cached_name
            for cached_name in sys.modules
            if any(cached_name == name or cached_name.startswith(f"{name}.") for name in names)
        }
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
            and isinstance(managed := self.objects.get(app_name), ManagedObject)
            and managed.type == "app"
            and managed.manually_stopped
        }

    async def _stop_plugin_apps(self, plugin_ns: str | None, update_actions: UpdateActions) -> set[str]:
        """Stops the apps running in the namespace of a plugin that just failed, so they can be
        restored by :py:meth:`~_start_plugin_apps` when the plugin reconnects."""
        if plugin_ns is not None:
            self.logger.info(f"Stopping apps from namespace '{plugin_ns}' because the plugin failed")
            running_apps = self.get_namespace_apps(plugin_ns) & self.running_apps
            previously_snapshotted = set().union(*self.stopped_plugin_apps.values()) if self.stopped_plugin_apps else set()
            retained_apps = self._retained_namespace_apps()
            namespace_retained_apps = {
                app_name
                for app_name in retained_apps
                if self.last_app_namespaces.get(app_name) == plugin_ns
            }
            cached_apps = {
                app_name
                for app_name, namespace in self.last_app_namespaces.items()
                if namespace == plugin_ns
                and app_name not in previously_snapshotted
                and isinstance(self.app_config.root.get(app_name), AppConfig)
            }
            app_names = running_apps | (cached_apps - namespace_retained_apps)
            dependency_seeds = app_names | namespace_retained_apps
            snapshot = self.stopped_plugin_apps.setdefault(plugin_ns, set())
            snapshot |= app_names
            deps = self.dependency_manager.app_deps.get_dependents(dependency_seeds)
            preserved_apps = (
                retained_apps
                - update_actions.apps.term_set
                - update_actions.apps.init_set
            )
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
            app_names = self.get_namespace_apps(plugin_ns) & self.running_apps
            app_names |= {
                name for name, namespace in self.last_app_namespaces.items()
                if namespace == plugin_ns
                and isinstance(cfg := self.app_config.root.get(name), AppConfig)
                and not cfg.disable
                and name not in self.stale_namespace_apps
                and (
                    (managed := self.objects.get(name)) is None
                    or (managed.type == "app" and not managed.manually_stopped)
                )
            }
            retained_apps = self._retained_namespace_apps()
            namespace_retained_apps = {
                name for name in retained_apps
                if self.last_app_namespaces.get(name) == plugin_ns
            }
            if popped := self.stopped_plugin_apps.pop(plugin_ns, set()):
                # Filter out apps whose config is gone, disabled, or not an app anymore
                app_names |= {
                    name for name in popped
                    if isinstance(cfg := self.app_config.root.get(name), AppConfig)
                    and not cfg.disable
                    and name not in self.stale_namespace_apps
                }  # fmt: skip
            running_namespaces = {
                name: getattr(managed.object, "namespace", None)
                for name, managed in self.objects.items()
                if managed.type == "app" and managed.running
            }
            app_names -= {
                name for name, namespace in running_namespaces.items()
                if namespace != plugin_ns
            }
            deps = self.dependency_manager.app_deps.get_dependents(app_names | namespace_retained_apps)
            known_apps = set(running_namespaces) | set(self.last_app_namespaces)
            known_apps |= set().union(*self.stopped_plugin_apps.values()) if self.stopped_plugin_apps else set()
            eligible_apps = (
                (deps & (known_apps | app_names))
                - retained_apps
                - self.cancelled_app_start_seeds
            )
            update_actions.apps.init |= eligible_apps
            return eligible_apps
        return set()

    async def _stop_apps(
        self,
        update_actions: UpdateActions,
        previous_rev_graph: dict[str, set[str]] | None = None,
        retained_plugin_stops: set[str] | None = None,
    ):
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
            successfully_stopped = await self.stop_app(app_name, delete=True)
            if successfully_stopped:
                self.logger.info("Stopped app '%s'", app_name)
                if app_name in indirect_stops:
                    update_actions.apps.init.add(app_name)
            else:
                failed_to_stop.add(app_name)

        if failed_to_stop:
            self.logger.debug("Removing %s apps because they failed to stop cleanly", len(failed_to_stop))
            update_actions.apps.init -= failed_to_stop
            update_actions.apps.reload -= failed_to_stop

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
        return {
            namespace
            for namespace, plugin in self.AD.plugins.plugin_objs.items()
            if not plugin.get("active", True)
        }

    def _blocked_app_starts(self, mode: UpdateMode, plugin_ns: str | None) -> set[str]:
        inactive_namespaces = self._inactive_plugin_namespaces()
        if not inactive_namespaces:
            return set()

        return {
            name for name, cfg in self.app_config.root.items()
            if isinstance(cfg, AppConfig)
        }

    async def _create_and_start_apps(
        self,
        update_actions: UpdateActions,
        mode: UpdateMode,
        plugin_ns: str | None,
        reconnect_candidates: set[str] | None = None,
    ) -> None:
        """Creates and starts apps that are in the init set of the update actions."""
        if failed := update_actions.apps.failed:
            self.logger.warning("Failed to start apps: %s", failed)

        enabled_apps = {
            name for name, cfg in self.app_config.root.items()
            if isinstance(cfg, AppConfig) and not cfg.disable
        }
        self.deferred_app_starts.intersection_update(enabled_apps)
        initially_manually_stopped = {
            name for name, managed in self.objects.items()
            if managed.type == "app" and managed.manually_stopped
        }
        self.deferred_app_starts.difference_update(initially_manually_stopped)
        update_actions.apps.init |= self.deferred_app_starts

        initial_inactive_namespaces = self._inactive_plugin_namespaces()
        blocked_apps = self._blocked_app_starts(mode, plugin_ns)
        eligible_apps = reconnect_candidates if self.AD.plugins.any_plugin_inactive() else None
        start_order = update_actions.apps.start_sort(
            self.dependency_manager,
            self.logger,
            blocked_apps,
            eligible_apps,
            self.running_apps,
            set(self.last_app_namespaces),
        )
        indirect_starts = set(start_order) - update_actions.apps.init_set
        self._filter_running_apps(indirect_starts, start_order)
        requested_apps = update_actions.apps.init_set - self.running_apps
        self.deferred_app_starts.update(
            name
            for name in requested_apps - set(start_order)
            if name in enabled_apps
            and name not in update_actions.apps.failed
            and name not in initially_manually_stopped
        )
        self.deferred_app_starts.difference_update(start_order)

        if not start_order:
            return

        self.logger.info("Starting apps: %s", start_order)
        if indirect_starts:
            self.logger.debug("Dependents: %s", indirect_starts)

        for app_name in start_order.copy():
            match self.app_config.root.get(app_name):
                case AppConfig(disable=False):
                    if await self.create_app_object(app_name) is None:
                        update_actions.apps.failed.add(app_name)
                        start_order.remove(app_name)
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
                        if (
                            isinstance(managed, ManagedObject)
                            and managed.manually_stopped
                            and (app_name not in initially_manually_stopped or app_name in requested_apps)
                        ):
                            self.deferred_app_starts.discard(app_name)
                            continue
                        if self._inactive_plugin_namespaces() - initial_inactive_namespaces:
                            newly_manually_stopped = {
                                name for name, stopped_app in self.objects.items()
                                if stopped_app.type == "app" and stopped_app.manually_stopped
                            } - initially_manually_stopped
                            cancelled_app_starts = newly_manually_stopped | find_all_dependents(
                                newly_manually_stopped,
                                self.dependency_manager.app_deps.rev_graph,
                            )
                            self.cancelled_app_start_seeds.update(
                                (cancelled_app_starts & requested_apps) - newly_manually_stopped
                            )
                            self.deferred_app_starts.difference_update(cancelled_app_starts)
                            self.deferred_app_starts.update(
                                name
                                for name in set(start_order[index:]) & requested_apps
                                if name in enabled_apps
                                and name not in cancelled_app_starts
                                and name not in update_actions.apps.failed
                                and not (
                                    isinstance(managed := self.objects.get(name), ManagedObject)
                                    and managed.manually_stopped
                                )
                            )
                            break
                        await safe_start(self)

    async def _import_modules(self, update_actions: UpdateActions) -> set[str]:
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
        modules = update_actions.modules.init_set | gm_modules
        load_order = self.dependency_manager.python_sort(modules)
        if load_order:
            self.logger.debug("Determined module load order: %s", load_order)
            for module_name in load_order:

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

                await safe_import(self)

    @executor_decorator
    def _find_sequences(self, names: set[str], files: Iterable[Path]) -> dict[str, Sequence]:
        """Finds sequences by name, ignoring everything else in the files"""
        found = {}
        for file in sorted(files):
            try:
                config = SequenceConfig.model_validate(read_config_file(file, app_config=True).get("sequence", {}))
            except Exception:
                continue  # This was already logged when the file last changed
            found |= {name: seq for name, seq in config.root.items() if name in names}
        return found

    async def _merge_sequences(self, update_actions: UpdateActions, new_cfg: AllAppConfig, changed_files: set[Path]) -> SequenceConfig:
        """Merges the sequences from the changed files with the ones from the other files, and adds any changes to the update actions"""

        def get_sequences(cfg: AllAppConfig) -> dict[str, Sequence]:
            return cfg.root["sequence"].root if "sequence" in cfg.root else {}

        current = get_sequences(self.app_config)
        merged = {name: seq for name, seq in current.items() if seq.config_path not in changed_files}
        merged |= get_sequences(new_cfg)

        if removed := current.keys() - merged.keys():
            # Another file could also define a sequence that was removed from a changed one
            other_files = self.config_filecheck.mtimes.keys() - changed_files
            merged |= await self._find_sequences(removed, other_files)

        for seq_name in merged.keys() - current.keys():
            self.logger.info(f"New sequence config: {seq_name}")
            update_actions.sequences.init.add(seq_name)

        for seq_name in current.keys() - merged.keys():
            self.logger.info(f"Sequence config deleted: {seq_name}")
            update_actions.sequences.term.add(seq_name)

        for seq_name in merged.keys() & current.keys():
            # Moving a sequence to another file doesn't change it
            new_seq, old_seq = (seqs[seq_name].model_dump(exclude={"config_path"}) for seqs in (merged, current))
            if not deep_compare(new_seq, old_seq):
                self.logger.info(f"Sequence config modified: {seq_name}")
                update_actions.sequences.reload.add(seq_name)
                seq_eid = self.AD.sequences.normalized(seq_name)
                update_actions.apps.reload |= self.dependency_manager.app_deps.get_dependents(seq_eid)
                update_actions.apps.reload.remove(seq_eid)

        return SequenceConfig(root=merged)

    async def _handle_sequence_change(self, update_actions: UpdateActions, update_mode: UpdateMode):
        # Ensure sequences are cancelled if need be
        await self.AD.sequences.remove_sequences(update_actions.sequences.term_set)

        # Update the sequence steps in the internal sequence entity
        if update_actions.sequences.changes or (update_mode == UpdateMode.INIT and "sequence" in self.app_config.root):
            await self.AD.sequences.update_sequence_entities(self.sequence_config)

    async def create_app(self, app: str, **app_config) -> None:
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
                await self.AD.loop.run_in_executor(
                    executor=self.AD.executor,
                    func=functools.partial(
                        write_config_file,
                        app_file,
                        **new_config
                    )
                )
            except Exception as exc:
                raise ade.AppConfigWriteFail(app_name=app, path=app_file) from exc
            else:
                data = {
                    "event_type": "app_created",
                    "data": {"app": app, **app_config},
                }
                self.AD.loop.create_task(self.AD.events.process_event("admin", data))
        else:
            # just update the in memory config
            app_config['name'] = app
            self.app_config.root[app] = AppConfig.model_validate(app_config)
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
                valid_app = (
                    app in self.get_managed_app_names(include_globals=False)
                    or (
                        app in self.pending_app_start_reservations
                        and isinstance(self.app_config.root.get(app), AppConfig)
                    )
                )
            else:
                valid_app = isinstance(self.app_config.root.get(app), AppConfig)
            if not valid_app:
                self.logger.warning("Specified app '%s' for service '%s' is not valid from %s", app, service, __name)
                return

        match (service, app):
            case ("start", str()):
                self._schedule_app_start(app)
            case ("stop", str()):
                for reservation in self.pending_app_start_reservations.get(app, ()):
                    reservation.set()
                asyncio.create_task(self.stop_app(app, delete=False))
            case ("restart", str()):
                self._schedule_app_start(app, restart=True)
            case ("reload", _):
                asyncio.create_task(self.check_app_updates(mode=UpdateMode.RELOAD_APPS))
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
