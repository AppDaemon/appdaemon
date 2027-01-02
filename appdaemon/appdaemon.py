import asyncio
import os
import threading
from asyncio import AbstractEventLoop
from contextlib import ExitStack
from contextvars import ContextVar, copy_context
from functools import partial
from pathlib import Path
from threading import RLock
from time import perf_counter
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Literal, TypeVar

from .admin_loop import AdminLoop
from .app_management import AppManagement
from .callbacks import Callbacks
from .events import Events
from .futures import Futures
from .models.config import AppDaemonConfig
from .plugin_management import PluginManagement
from .scheduler import Scheduler
from .sequences import Sequences
from .services import Services
from .state import State
from .storage import Storage
from .auth import AuthManager
from .thread_async import ThreadAsync
from .threads import Threading
from .utility_loop import Utility
from .extensions import ExtensionManager
from .housekeeping import Housekeeping
from .runtime_activity import RuntimeActivity
from .runtime import RuntimeConstructionError, RuntimeExecutor, RuntimeImportPaths, RuntimeShutdownError, ShutdownResult

T = TypeVar("T")
_shutdown_cleanup: ContextVar["AppDaemon | None"] = ContextVar("runtime_shutdown_cleanup", default=None)

if TYPE_CHECKING:
    from .configuration import ConfigurationManagement
    from .http import HTTP
    from .logging import Logging
    from .models.config.misc import StorageConfig
    from .supervisor import RuntimeSupervisor


class AppDaemon:
    """Top-level container for the subsystem objects. This gets passed to the subsystem objects and stored in them as
    the ``self.AD`` attribute.

    Asyncio:

    :class:`~concurrent.futures.ThreadPoolExecutor`

    Subsystems:

    .. list-table::
        :widths: 25, 50
        :header-rows: 1

        * - Attribute
          - Object
        * - ``app_management``
          - :class:`~.app_management.AppManagement`
        * - ``callbacks``
          - :class:`~.callbacks.Callbacks`
        * - ``events``
          - :class:`~.events.Events`
        * - ``futures``
          - :class:`~.futures.Futures`
        * - ``http``
          - :class:`~.http.HTTP`
        * - ``plugins``
          - :class:`~.plugin_management.Plugins`
        * - ``scheduler``
          - :class:`~.scheduler.Scheduler`
        * - ``services``
          - :class:`~.services.Services`
        * - ``sequences``
          - :class:`~.sequences.Sequences`
        * - ``state``
          - :class:`~.state.State`
        * - ``threading``
          - :class:`~.threading.Threading`
        * - ``utility``
          - :class:`~.utility_loop.Utility`


    """

    # asyncio
    loop: AbstractEventLoop
    """Main asyncio event loop
    """
    executor: RuntimeExecutor
    """Executes functions from a pool of async threads. Configured with the ``threadpool_workers`` key. Defaults to 10.
    """
    exit_stack: ExitStack

    # subsystems
    app_management: AppManagement
    callbacks: Callbacks
    events: Events
    futures: Futures
    logging: "Logging"
    plugins: PluginManagement
    scheduler: Scheduler
    services: Services
    sequences: Sequences
    state: State
    storage: Storage
    threading: Threading
    thread_async: ThreadAsync
    utility: Utility
    extensions: ExtensionManager

    admin_loop: "AdminLoop"
    http: "HTTP | None" = None
    runtime_supervisor: "RuntimeSupervisor | None" = None
    configuration_management: "ConfigurationManagement | None" = None
    _runtime_generation: str | None = None
    global_lock: RLock

    @property
    def runtime_generation(self) -> str | None:
        return self._runtime_generation

    stop_event: asyncio.Event
    """Flag to indicate that AppDaemon is stopping. Set by :meth:`~.appdaemon.AppDaemon.stop` and checked by subsystems."""
    stop_time: float = 0.0
    """Stores the value of perf_counter() when self.stop is first called."""

    def __init__(
        self,
        logging: "Logging",
        loop: AbstractEventLoop,
        ad_config_model: AppDaemonConfig,
        exit_stack: ExitStack | None = None,
        extension_config: dict[str, Any] | None = None,
        storage_config: "StorageConfig | None" = None,
        auth_config: "Any | None" = None,
    ) -> None:
        self.logging = logging
        self.loop = loop
        self.exit_stack = exit_stack if exit_stack is not None else ExitStack()
        self.shutdown_state: Literal["running", "stopping", "safe", "unsafe"] = "running"
        self.shutdown_result: ShutdownResult | None = None
        self._shutdown_task: asyncio.Task[ShutdownResult] | None = None
        self._namespace_executor: RuntimeExecutor | None = None
        self._runtime_tasks: set[asyncio.Task[Any]] = set()
        self.stop_event = asyncio.Event()
        self.import_path_ownership = RuntimeImportPaths()
        self.config = ad_config_model
        self.booted = "booting"
        self.logger = logging.get_logger()
        self.logging.register_ad(self)  # needs to go last to reference the config object
        self._construction_failure: str | None = None
        self._shutdown_logger = self.logging.get_child("_shutdown")
        try:
            self._construct_subsystems(extension_config, storage_config, auth_config)
        except Exception as error:
            self._construction_failure = type(error).__name__
            self.stopping = True
            raise RuntimeConstructionError(self) from error

    def _construct_subsystems(
        self,
        extension_config: dict[str, Any] | None,
        storage_config: "StorageConfig | None",
        auth_config: Any | None,
    ) -> None:
        self.activity = RuntimeActivity(self)
        storage_url = getattr(storage_config, "url", None) if storage_config is not None else None
        self.storage = Storage(self.config_dir, storage_url, logger=self.logging.get_child("storage"))
        self._database_ownership = self.storage.database_ownership()
        self.auth = AuthManager(
            self,
            config=auth_config,
            logger=self.logging.get_child("auth"),
        )
        self.housekeeping = Housekeeping(self.logging.get_child("housekeeping"))
        self.housekeeping.register("sessions", self.auth.cleanup_expired_sessions)

        self.global_lock = RLock()
        self.global_vars: Any = {}
        self.main_thread_id = threading.current_thread().ident

        # Initialize subsystems
        self.callbacks = Callbacks(self)
        self.events = Events(self)
        self.services = Services(self)
        self.sequences = Sequences(self)
        self.sched = Scheduler(self)
        self.state = State(self)
        self.thread_async = ThreadAsync(self)
        self.futures = Futures(self)

        if not self.apps_enabled:
            self.logger.info("Apps are disabled, skipping app management initialization")
        else:
            assert self.config_dir is not None, "Config_dir not set. This is a development problem"
            assert self.config_dir.exists(), f"{self.config_dir} does not exist"
            assert os.access(
                self.config_dir,
                os.R_OK | os.X_OK,
            ), f"{self.config_dir} does not have the right permissions"

            # this will always be None because it never gets set in ad_kwargs in __main__.py
            if self.app_dir is None:
                self.app_dir = self.config_dir / "apps"
                if not self.app_dir.exists():
                    self.app_dir.mkdir()
                assert os.access(
                    self.app_dir,
                    os.R_OK | os.W_OK | os.X_OK,
                ), f"{self.app_dir} does not have the right permissions"

            self.logger.info(f"Using {self.app_dir} as app_dir")

            self.app_management = AppManagement(self)

        self.threading = Threading(self)
        self.executor = RuntimeExecutor(
            self.threadpool_workers, lambda: self.require_runtime_work(cleanup=self.in_shutdown_cleanup)
        )
        self.utility = Utility(self)
        self.admin_loop = AdminLoop(self)
        self.plugins = PluginManagement(self, self.config.plugins)
        self.extensions = ExtensionManager(self, extension_config)

    #
    # Property definitions
    #

    @property
    def api_port(self) -> int | None:
        return self.config.api_port

    @property
    def app_dir(self) -> Path:
        """Defined in the main YAML config under ``appdaemon.app_dir``. Defaults to ``./apps``"""
        return self.config.app_dir

    @app_dir.setter
    def app_dir(self, path: os.PathLike) -> None:
        self.config.app_dir = Path(path)

    @property
    def apps_enabled(self):
        """Flag for whether ``disable_apps`` was set in the AppDaemon config"""
        return not self.config.disable_apps

    @apps_enabled.setter
    def apps_enabled(self, value: bool) -> None:
        """Set whether apps are enabled or disabled"""
        self.config.disable_apps = not value
        action = "enabled" if value else "disabled"
        self.logger.info(f"Apps {action}")

    @property
    def certpath(self):
        return self.config.cert_verify

    @property
    def check_app_updates_profile(self):
        return self.config.check_app_updates_profile

    @property
    def config_dir(self):
        """Path to the AppDaemon configuration files. Defaults to the first folder that has ``./apps``

        - ``~/.homeassistant``
        - ``/etc/appdaemon``
        """
        return self.config.config_dir

    @config_dir.setter
    def config_dir(self, path: os.PathLike) -> None:
        self.config.config_dir = Path(path)

    @property
    def config_file(self):
        return self.config.config_file

    @property
    def elevation(self):
        return self.config.elevation

    @property
    def endtime(self):
        return self.config.endtime

    @property
    def exclude_dirs(self):
        return self.config.exclude_dirs

    @property
    def import_paths(self):
        return self.config.import_paths

    @property
    def invalid_config_warnings(self):
        return self.config.invalid_config_warnings

    @property
    def latitude(self):
        return self.config.latitude

    @property
    def load_distribution(self):
        return self.config.load_distribution

    @property
    def log_thread_actions(self):
        return self.config.log_thread_actions

    @property
    def loglevel(self):
        return self.config.loglevel

    @property
    def longitude(self):
        return self.config.longitude

    @property
    def missing_app_warnings(self):
        return self.config.invalid_config_warnings

    @property
    def module_debug(self):
        return self.config.module_debug

    @property
    def namespaces(self):
        return self.config.namespaces

    @property
    def production_mode(self):
        return self.config.production_mode

    @production_mode.setter
    def production_mode(self, mode: bool):
        self.config.production_mode = mode
        action = "activated" if mode else "deactivated"
        self.logger.info("AD Production Mode %s", action)

    @property
    def qsize_warning_iterations(self):
        return self.config.qsize_warning_iterations

    @property
    def qsize_warning_step(self):
        return self.config.qsize_warning_step

    @property
    def qsize_warning_threshold(self):
        return self.config.qsize_warning_threshold

    @property
    def real_time(self) -> bool:
        """Flag for whether the AppDaemon instance is running in real time or not."""
        return self.config.timewarp == 1

    @real_time.setter
    def real_time(self, value: bool) -> None:
        """Set the AppDaemon instance to run in real time or not."""
        if value:
            self.timewarp = 1.0
        else:
            raise NotImplementedError("Setting real_time to False is not supported. Set timewarp to a value other than 1.0 instead.")

    @property
    def starttime(self):
        return self.config.starttime

    @property
    def stopping(self) -> bool:
        """Check if the AppDaemon instance is stopping."""
        return self.stop_event.is_set()

    @stopping.setter
    def stopping(self, value: bool) -> None:
        """Set the stopping state of the AppDaemon instance."""
        if value:
            self.stop_event.set()
            self.logger.debug("Set stop event")
        else:
            self.stop_event.clear()

    @property
    def thread_duration_warning_threshold(self):
        return self.config.thread_duration_warning_threshold

    @property
    def threadpool_workers(self):
        return self.config.threadpool_workers

    @property
    def time_zone(self):
        return self.config.time_zone

    @property
    def timewarp(self):
        return self.config.timewarp

    @timewarp.setter
    def timewarp(self, value: float):
        """Set the timewarp value for the AppDaemon instance."""
        if not isinstance(value, (int, float)):
            raise TypeError("Timewarp must be a number.")
        self.config.timewarp = value
        self.logger.info(f"Timewarp set to {value}")

    @property
    def tz(self):
        return self.config.time_zone

    @property
    def use_stream(self):
        return self.config.use_stream

    @property
    def write_toml(self):
        return self.config.write_toml

    @property
    def utility_delay(self):
        return self.config.utility_delay

    def start(self) -> None:
        """Start AppDaemon, which also starts all the component subsystems like the scheduler, etc.

        - :meth:`ThreadAsync <appdaemon.thread_async.ThreadAsync.start>`
        - :meth:`Utility <appdaemon.utility_loop.Utility.start>`

        Note: The scheduler is started by the utility loop after plugins are ready.
        """
        self.require_runtime_work()
        self.logger.debug("Starting AppDaemon")
        self.thread_async.start()
        self.utility.start()
        self.state.start()

    async def initialize(self) -> None:
        """Initialize persistence before normal subsystems begin execution."""
        self.require_runtime_work()
        try:
            self._database_ownership.acquire()
            await self.storage.initialize()
            await self.auth.initialize()
            await self.housekeeping.start()
        except BaseException:
            await self.stop()
            raise

    @property
    def in_shutdown_cleanup(self) -> bool:
        return _shutdown_cleanup.get() is self and self.shutdown_state == "stopping"

    def require_runtime_work(self, *, cleanup: bool = False) -> None:
        if self.stopping and not (cleanup and self.in_shutdown_cleanup):
            raise RuntimeShutdownError("The AppDaemon runtime is shutting down; new operational work is not accepted")

    def own_task(self, task: asyncio.Task[T]) -> asyncio.Task[T]:
        if task not in self._runtime_tasks:
            self._runtime_tasks.add(task)
            task.add_done_callback(self._runtime_tasks.discard)
        return task

    def create_task(self, coroutine: Coroutine[Any, Any, T], *, name: str | None = None, cleanup: bool = False) -> asyncio.Task[T]:
        try:
            self.require_runtime_work(cleanup=cleanup)
        except RuntimeShutdownError:
            coroutine.close()
            raise
        return self.own_task(self.loop.create_task(coroutine, name=name))

    async def run_in_executor(self, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        self.require_runtime_work(cleanup=self.in_shutdown_cleanup)
        future = self.loop.run_in_executor(self.executor, partial(copy_context().run, function, *args, **kwargs))

        async def wait_for_work() -> T:
            return await future

        return await self.create_task(wait_for_work(), name="runtime executor work", cleanup=self.in_shutdown_cleanup)

    async def stop(self) -> ShutdownResult:
        """Share one bounded retirement operation; unsafe results prohibit replacement."""
        if asyncio.current_task() in self._runtime_tasks:
            raise RuntimeShutdownError("A runtime-owned task cannot await its own retirement")
        if self._shutdown_task is None:
            self.stop_time = perf_counter()
            self.stopping = True
            self.shutdown_state = "stopping"
            self._shutdown_task = self.loop.create_task(self._retire_runtime(), name="runtime shutdown")
        return await asyncio.shield(self._shutdown_task)

    async def _retire_runtime(self) -> ShutdownResult:
        try:
            return await self._stop_runtime()
        except Exception as error:
            self._shutdown_logger.exception("Unexpected runtime retirement failure; replacement is prohibited")
            if hasattr(self, "storage"):
                self.storage.close_admission()
            self.shutdown_state = "unsafe"
            self.shutdown_result = ShutdownResult("unsafe", (f"retirement: {type(error).__name__}",))
            return self.shutdown_result

    async def _shutdown_phase(self, name: str, coroutine: Coroutine[Any, Any, Any], failures: list[str], timeout: float = 3) -> None:
        async def execute() -> None:
            token = _shutdown_cleanup.set(self)
            try:
                await coroutine
            finally:
                _shutdown_cleanup.reset(token)

        task = self.own_task(self.loop.create_task(execute(), name=f"shutdown {name}"))
        done, pending = await asyncio.wait({task}, timeout=timeout)
        if pending:
            task.cancel()
            failures.append(f"{name}: timeout")
            self._shutdown_logger.error("Runtime shutdown phase '%s' timed out; retirement is unsafe", name)
        elif task.cancelled():
            failures.append(f"{name}: cancelled")
            self._shutdown_logger.error("Runtime shutdown phase '%s' was cancelled", name)
        elif done and (error := task.exception()) is not None:
            failures.append(f"{name}: {type(error).__name__}")
            self._shutdown_logger.error("Runtime shutdown phase '%s' failed (%s)", name, type(error).__name__)

    async def _stop_runtime(self) -> ShutdownResult:
        self._shutdown_logger.info("Stopping AppDaemon")
        failures: list[str] = []
        if self._construction_failure is not None:
            failures.append(f"construction: {self._construction_failure}")
        outstanding: list[str] = []
        if hasattr(self, "admin_loop"):
            await self._shutdown_phase("statistics", self.admin_loop.stop(), failures)
        if self.http is not None:
            await self._shutdown_phase("http", self.http.stop_server(), failures, timeout=5)
        if (utility := getattr(self, "utility", None)) is not None and (task := getattr(utility, "loop_task", None)) is not None:
            async def stop_monitoring() -> None:
                if task.done():
                    return
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await self._shutdown_phase("monitoring", stop_monitoring(), failures)
        if self.apps_enabled and hasattr(self, "app_management"):
            await self._shutdown_phase("applications", self.app_management.stop(), failures)
        if hasattr(self, "extensions"):
            await self._shutdown_phase("extensions", self.extensions.stop(), failures, timeout=10)
        if hasattr(self, "plugins"):
            await self._shutdown_phase("plugins", self.plugins.stop(), failures)
        if hasattr(self, "thread_async"):
            self.thread_async.stop()
        if hasattr(self, "sched"):
            self.sched.stop()
        if hasattr(self, "threading"):
            self.threading.stop()
        if hasattr(self, "housekeeping"):
            await self._shutdown_phase("housekeeping", self.housekeeping.stop(), failures)

        tasks = {task for task in self._runtime_tasks if not task.done()}
        for task in tasks:
            task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            if pending:
                outstanding.append(f"runtime tasks: {len(pending)}")
        if hasattr(self, "executor"):
            self.executor.shutdown(wait=False, cancel_futures=True)
        if self.http is not None:
            self.http.executor.shutdown(wait=False, cancel_futures=True)
        deadline = self.loop.time() + 3
        while self.loop.time() < deadline:
            executor_threads = self.executor.live_threads if hasattr(self, "executor") else ()
            app_threads = self.threading.live_threads if hasattr(self, "threading") else ()
            http_threads = self.http.executor.live_threads if self.http is not None else ()
            if not executor_threads and not app_threads and not http_threads:
                break
            await asyncio.sleep(0.01)
        if hasattr(self, "executor") and self.executor.live_threads:
            outstanding.append(f"executor threads: {len(self.executor.live_threads)}")
        if hasattr(self, "threading") and self.threading.live_threads:
            outstanding.append(f"application threads: {len(self.threading.live_threads)}")
        if self.http is not None and self.http.executor.live_threads:
            outstanding.append(f"http executor threads: {len(self.http.executor.live_threads)}")

        # Retain persistence ownership while old execution can still write to it.
        if not outstanding:
            if hasattr(self, "state"):
                namespace_executor = RuntimeExecutor(1, lambda: self.require_runtime_work(cleanup=self.in_shutdown_cleanup))
                self._namespace_executor = namespace_executor

                async def close_namespaces() -> None:
                    await self.loop.run_in_executor(namespace_executor, self.state.stop)

                await self._shutdown_phase("namespaces", close_namespaces(), failures)
                namespace_executor.shutdown(wait=False, cancel_futures=True)
                deadline = self.loop.time() + 3
                while namespace_executor.live_threads and self.loop.time() < deadline:
                    await asyncio.sleep(0.01)
                if namespace_executor.live_threads:
                    outstanding.append("persistent namespace cleanup thread")
        if not outstanding:
            if hasattr(self, "auth"):
                await self._shutdown_phase("authorization", self.auth.dispose(), failures)
            if hasattr(self, "storage"):
                await self._shutdown_phase("storage", self.storage.dispose(), failures, timeout=4)
        if self.http is not None and (self.http.runner is not None or self.http.site is not None):
            outstanding.append("http listener or runner")
        if hasattr(self, "extensions") and (
            self.extensions.active_instances or self.extensions.active_contexts or self.extensions._failed_retirements
        ):
            outstanding.append("extension instances or contexts")
        pending = [task for task in self._runtime_tasks if not task.done()]
        if pending and not any(item.startswith("runtime tasks:") for item in outstanding):
            outstanding.append(f"runtime tasks: {len(pending)}")
        if hasattr(self, "storage") and self.storage.engine is not None:
            outstanding.append("storage engine or leases")
        if self.apps_enabled and hasattr(self, "app_management") and self.app_management.get_managed_app_names(include_globals=False, running=True):
            outstanding.append("running applications")
        if failures or outstanding:
            if hasattr(self, "storage"):
                self.storage.close_admission()
            self.shutdown_state = "unsafe"
            self.shutdown_result = ShutdownResult("unsafe", tuple(failures), tuple(outstanding))
            self._shutdown_logger.error(
                "AppDaemon retirement is unsafe: phases=%s resources=%s. Operator-directed process recovery is required.",
                failures, outstanding,
            )
            return self.shutdown_result

        self.exit_stack.close()
        self.import_path_ownership.close()
        if hasattr(self, "thread_async"):
            self.thread_async.clear()
        self.logging.unregister_ad(self, keep_binding=True)
        self._database_ownership.release()
        self.logging.unregister_ad(self)
        self.shutdown_state = "safe"
        self.shutdown_result = ShutdownResult("safe")
        self._shutdown_logger.info("AppDaemon runtime retired safely")
        self._shutdown_logger.info("AppDaemon is stopped")
        return self.shutdown_result

    #
    # Utilities
    #

    def register_http(self, http: "HTTP"):
        """Sets the ``self.http`` attribute with a :class:`~.http.HTTP` object."""

        self.http = http
