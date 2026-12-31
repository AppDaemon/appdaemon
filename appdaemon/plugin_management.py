import abc
import asyncio
import datetime
import importlib
import threading
import traceback
import uuid
from collections import deque
from collections.abc import Generator, Iterable
from dataclasses import dataclass, field
from logging import Logger
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Type

from . import exceptions as ade
from .app_management import FAILED_STATES, UpdateMode
from .models.config import AppConfig
from .models.config.plugin import PluginConfig
from .utils.functools import warning_decorator

if TYPE_CHECKING:
    from .adapi import ADAPI
    from .appdaemon import AppDaemon


@dataclass
class PluginLifecycleOperation:
    target: str
    requested: Literal["disconnect", "reconnect", "restart"]
    generation: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: Literal["pending", "running", "succeeded", "conflict", "cancelled", "failed", "partial", "blocked"] = "pending"
    diagnostic: str | None = None
    result_generation: str | None = None
    effects: list[dict[str, Any]] = field(default_factory=list)


class PluginBase(abc.ABC):
    """
    Base class for plugins to set up _logging
    """

    AD: "AppDaemon"
    name: str
    config: PluginConfig
    logger: Logger
    diag: Logger
    plugin_meta: dict[str, dict]
    plugins: dict[str, dict]

    bytes_sent: int
    bytes_recv: int
    requests_sent: int
    updates_recv: int
    last_check_ts: float

    connect_event: asyncio.Event
    ready_event: asyncio.Event

    constraints: list

    first_time: bool = True
    payload_metrics_supported: bool = False
    """Flag for this being the first time the plugin has made a connection.

    The first connection a plugin makes is handled a little differently
    because it'll be at startup and it'll be before any apps have been
    loaded.
    """

    def __init__(self, ad: "AppDaemon", name: str, config: PluginConfig):
        self.AD = ad
        self.name = name
        self.config = config
        self.generation = uuid.uuid4().hex
        self.connection_epoch = 0
        self.administrative_disconnect = False
        self._administrative_reconnect_event = asyncio.Event()
        self.logger = self.AD.logging.get_child(name)
        self.diag = self.AD.logging.get_diag().getChild(name)
        self.error = self.AD.logging.get_error().getChild(name)
        self.connect_event = asyncio.Event()
        self.ready_event = asyncio.Event()
        self.constraints = []

        # Performance Data
        self.bytes_sent = 0
        self.bytes_recv = 0
        self.requests_sent = 0
        self.updates_recv = 0
        self.last_check_ts = 0
        self._payload_lock = threading.Lock()
        self._payload_sent = 0
        self._payload_received = 0
        self._payload_previous = (monotonic(), 0, 0)
        self.payload_sample: dict[str, Any] | None = None

    @property
    def namespace(self) -> str:
        """Main namespace of the plugin"""
        return self.config.namespace

    @namespace.setter
    def namespace(self, new: str):
        self.config.namespace = new

    @property
    def namespaces(self) -> list[str]:
        """Extra namespaces for the plugin"""
        return self.config.namespaces

    @namespaces.setter
    def namespaces(self, new: Iterable[str]):
        match new:
            case str():
                new = [new]
            case Iterable():
                new = new if isinstance(new, list) else list(new)
        self.config.namespaces = new

    @property
    def all_namespaces(self) -> list[str]:
        """A list of namespaces that includes the main namespace as well as any
        extra ones."""
        return [self.namespace] + self.namespaces

    @property
    def is_ready(self) -> bool:
        return self.ready_event.is_set()

    def request_administrative_disconnect(self) -> None:
        """Suppress this instance's automatic connection loop."""
        self.administrative_disconnect = True
        self.connection_epoch += 1
        self._administrative_reconnect_event.clear()

    def request_administrative_reconnect(self) -> None:
        """Allow this retained instance to reconnect."""
        self.administrative_disconnect = False
        self.connection_epoch += 1
        self._administrative_reconnect_event.set()

    def is_current_plugin_instance(self) -> bool:
        found = getattr(self.AD.plugins, "_plugin_entry", lambda _name: None)(self.name)
        return isinstance(found, tuple) and found[1].get("object") is self

    async def administrative_disconnect_transport(self) -> None:
        """Override in plugin implementations that own external transports."""
        stop = getattr(self, "stop", None)
        if callable(stop):
            result = stop()
            if asyncio.iscoroutine(result):
                await result

    async def administrative_reconnect_transport(self) -> None:
        """Override to resume a retained plugin instance."""
        return None

    def set_log_level(self, level):
        self.logger.setLevel(self.AD.logging.log_levels[level])

    def update_perf(self, **kwargs):
        self.bytes_sent += kwargs.get("bytes_sent", 0)
        self.bytes_recv += kwargs.get("bytes_recv", 0)
        self.requests_sent += kwargs.get("requests_sent", 0)
        self.updates_recv += kwargs.get("updates_recv", 0)

    def record_payload(self, *, sent: int = 0, received: int = 0) -> None:
        with self._payload_lock:
            self._payload_sent += sent
            self._payload_received += received

    def sample_payload(self, now: float, timestamp: str, interval: float) -> None:
        with self._payload_lock:
            previous, sent, received = self._payload_previous
            duration = now - previous
            if duration <= 0:
                return
            self.payload_sample = {
                "sent_per_second": (self._payload_sent - sent) / duration,
                "received_per_second": (self._payload_received - received) / duration,
                "sampled_at": timestamp,
                "interval_seconds": interval,
            }
            self._payload_previous = (now, self._payload_sent, self._payload_received)

    @abc.abstractmethod
    async def get_updates(self):
        raise NotImplementedError

    @abc.abstractmethod
    async def get_complete_state(self):
        raise NotImplementedError

    # @abc.abstractmethod
    async def remove_entity(self, namespace: str, entity: str) -> None:
        pass

    # @abc.abstractmethod
    # async def set_plugin_state(
    #     self,
    #     namespace: str,
    #     entity_id: str,
    #     state: Any | None = None,
    #     attributes: Any | None = None,
    # ) -> dict[str, Any] | None:
    #     pass

    # @abc.abstractmethod
    async def fire_plugin_event(
        self,
        event: str,
        namespace: str,
        timeout: str | int | float | datetime.timedelta | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:  # fmt: skip
        raise NotImplementedError

    @warning_decorator(error_text="Unexpected error during notify_plugin_started()")
    async def notify_plugin_started(self, meta: dict, state: dict | None):
        """Notifys the AD internals that the plugin has started

        - sets the namespace state in self.AD.state
        - adds the plugin entity in self.AD.state
        - sets the plugin object to active
        - fires a ``plugin_started`` event

        Arguments:
            meta (dict):
            state (dict):
        """
        if self.AD.stopping:
            return  # return early if stopping
        if state is None:
            self.logger.warning("Plugin %s returned no state during startup; not starting plugin", self.name)
            return
        entry = self.AD.plugins.plugin_objs.get(self.namespace)
        if entry is None or entry.get("object") is not self:
            return
        if self.administrative_disconnect or self.AD.plugins._administrative_intent.get(self.name) == "disconnected":
            return

        await self.AD.plugins.refresh_update_time(self.name)
        self.AD.plugins.process_meta(meta, self.name)

        event = {"event_type": "plugin_started", "data": {"name": self.name}}
        for ns in self.all_namespaces:
            event_coro = self.AD.events.process_event(ns, event)
            self.AD.create_task(event_coro)
            self.AD.plugins.plugin_meta[ns] = meta
            await self.AD.state.set_namespace_state(
                namespace=ns,
                state=state,
                persist=self.config.persist_entities
            )  # fmt: skip

            if (
                self.administrative_disconnect
                or self.AD.plugins._administrative_intent.get(self.name) == "disconnected"
                or self.AD.plugins.plugin_objs.get(self.namespace, {}).get("object") is not self
            ):
                return

            # This accounts for the case where there's not a plugin associated with the object
            if po := self.AD.plugins.plugin_objs.get(ns):
                po["active"] = True

        operation = None
        if self.AD.plugins._administrative_intent.get(self.name) != "disconnected":
            self.AD.plugins._connection_status[self.name] = "connected"
            operation = self.AD.plugins._active_plugin_lifecycle_operations.get(self.name)
            if operation is None or operation.requested not in {"reconnect", "restart"} or operation.status != "running":
                operation = None

        admin_entity = f"plugin.{self.name}"
        if not self.AD.state.entity_exists("admin", admin_entity):
            await self.AD.state.add_entity(
                namespace="admin",
                entity=admin_entity,
                state="active",
                attributes={
                    "bytes_sent_ps": 0,
                    "bytes_recv_ps": 0,
                    "requests_sent_ps": 0,
                    "updates_recv_ps": 0,
                    "totalcallbacks": 0,
                    "instancecallbacks": 0,
                },
            )

        if not self.first_time and self.AD.apps_enabled:
            apps = self.AD.app_management
            affected = set(apps.stopped_plugin_apps.get(self.name, set())) if operation is not None else set()

            async def restore_apps():
                try:
                    await apps.check_app_updates(plugin_ns=self.namespace, mode=UpdateMode.PLUGIN_RESTART)
                    if operation is None or operation.status != "running":
                        return
                    found = self.AD.plugins._plugin_entry(self.name)
                    if found is None or found[1].get("object") is not self:
                        operation.status = "cancelled"
                        operation.diagnostic = "PluginGenerationChanged"
                        return
                    if self.AD.plugins._administrative_intent.get(self.name) == "disconnected":
                        operation.status = "blocked"
                        operation.diagnostic = "PluginAdministrativelyDisconnected"
                        return
                    for app_name in sorted(affected):
                        if app_name in apps._app_starts_in_progress:
                            async with apps._app_transition_lock(app_name):
                                pass
                        config = apps.app_config.root.get(app_name)
                        managed = apps.objects.get(app_name)
                        if (
                            not isinstance(config, AppConfig)
                            or config.disable
                            or app_name in apps.manually_stopped_apps
                            or (managed is not None and managed.manually_stopped)
                        ):
                            continue
                        status = (
                            "succeeded"
                            if apps.is_app_running(app_name)
                            else "failed"
                            if await apps.get_state(app_name) in FAILED_STATES
                            else "blocked"
                        )
                        operation.effects.append({"app": app_name, "status": status})
                    found = self.AD.plugins._plugin_entry(self.name)
                    if found is None or found[1].get("object") is not self:
                        operation.status = "cancelled"
                        operation.diagnostic = "PluginGenerationChanged"
                        return
                    if self.AD.plugins._administrative_intent.get(self.name) == "disconnected":
                        operation.status = "blocked"
                        operation.diagnostic = "PluginAdministrativelyDisconnected"
                        return
                    if not found[1].get("active", False) or not self.is_ready:
                        operation.status = "blocked"
                        operation.diagnostic = "PluginConnectionLost"
                        return
                    operation.result_generation = self.generation
                    if any(effect["status"] != "succeeded" for effect in operation.effects):
                        operation.status = "partial"
                        operation.diagnostic = "AffectedApplicationNotRestored"
                    else:
                        operation.status = "succeeded"
                except asyncio.CancelledError:
                    if operation is not None and operation.status == "running":
                        operation.status = "cancelled"
                    raise
                except Exception as error:
                    if operation is not None and operation.status == "running":
                        operation.status = "failed"
                        operation.diagnostic = type(error).__name__[:80]
                    self.logger.exception("Application restoration failed after plugin '%s' reconnected", self.name)

            self.AD.create_task(restore_apps())
        elif operation is not None:
            current = self.AD.plugins.plugin_objs.get(self.namespace, {})
            if (
                current.get("object") is self
                and current.get("active", False)
                and self.is_ready
                and not self.administrative_disconnect
            ):
                operation.status = "succeeded"
                operation.result_generation = self.generation
            else:
                operation.status = "blocked"
                operation.diagnostic = "PluginConnectionLost"


class PluginManagement:
    """Subsystem container for managing plugins"""

    AD: "AppDaemon"
    """Reference to the top-level AppDaemon container object
    """
    config: dict[str, PluginConfig]
    """Config as defined in the appdaemon.plugins section of appdaemon.yaml
    """
    logger: Logger
    """Standard python logger named ``AppDaemon._plugin_management``
    """
    error: Logger
    """Standard python logger named ``Error``
    """
    plugin_meta: dict[str, dict[str, Any]]
    """Dictionary storing the metadata for the loaded plugins.
    {<namespace>: <metadata dict>}
    """
    plugin_objs: dict[str, dict[str, PluginBase | bool | str]]
    """Dictionary storing the instantiated plugin objects.
    ``{<namespace>: {
    "object": <PluginBase>,
    "active": <bool>,
    "name": <str>
    }}``

    The ``active`` flag is purely a runtime failure signal: True from registration, set False only by
    ``notify_plugin_stopped``, and set True again by ``notify_plugin_started``.
    """
    required_meta = ["latitude", "longitude", "elevation", "time_zone"]
    last_plugin_state: dict[str, datetime.datetime]

    def __init__(self, ad: "AppDaemon", config: dict[str, PluginConfig]):
        self.AD = ad
        self.config = config

        self.plugin_meta = {}
        self.plugin_objs = {}
        self.last_plugin_state = {}
        self._plugin_lifecycle_locks: dict[str, asyncio.Lock] = {}
        self._plugin_lifecycle_operations: deque[PluginLifecycleOperation] = deque(maxlen=256)
        self._active_plugin_lifecycle_operations: dict[str, PluginLifecycleOperation] = {}
        self._plugin_tasks: dict[str, asyncio.Task] = {}
        self._administrative_intent: dict[str, Literal["connected", "disconnected"]] = {}
        self._connection_status: dict[str, Literal["connected", "connecting", "reconnecting", "disconnecting", "disconnected", "failed", "unknown"]] = {}

        self.perf_count = 0

        self.logger = ad.logging.get_child("_plugin_management")
        self.error = self.AD.logging.get_error()

        # Add built in plugins to path
        for plugin_path in self.plugin_paths:
            self.AD.import_path_ownership.add(plugin_path.as_posix())
            plugin_file = plugin_path / f"{plugin_path.name}plugin.py"
            if not plugin_file.exists():
                self.logger.warning(f"Plugin module {plugin_file} does not exist")

        # Now custom plugins
        custom_plugin_dir = self.AD.config_dir / "custom_plugins"
        if custom_plugin_dir.exists() and custom_plugin_dir.is_dir():
            custom_plugins = [
                p for p in custom_plugin_dir.iterdir()
                if p.is_dir()
                and not p.name.startswith("_")
            ]  # fmt: skip
        else:
            custom_plugins = []
        for plugin_path in custom_plugins:
            self.AD.import_path_ownership.add(plugin_path.as_posix())
            assert (plugin_path / f"{plugin_path.name}plugin.py").exists(), "Plugin module does not exist"

        # get the names up here to avoid some unnecessary iteration later
        built_ins = self.plugin_names

        for name, cfg in self.config.items():
            if self.config[name].disabled:
                self.logger.info("Plugin '%s' disabled", name)
            else:
                if name.lower() in built_ins:
                    msg = "Loading built-in plugin '%s' using '%s' from '%s'"
                else:
                    msg = "Loading custom plugin '%s' using '%s' from '%s'"
                self.logger.info(
                    msg,
                    name,
                    cfg.plugin_class,
                    cfg.plugin_module,
                )

                try:
                    try:
                        module = importlib.import_module(cfg.plugin_module)
                    except ModuleNotFoundError as e:
                        raise ade.PluginMissingError(cfg.type, name) from e
                    except SyntaxError as e:
                        raise ade.PluginLoadError(cfg.type, name) from e

                    try:
                        plugin_class: Type[PluginBase] = getattr(module, cfg.plugin_class)
                    except AttributeError as e:
                        raise ade.PluginMissingError(cfg.type, name) from e

                    try:
                        plugin: PluginBase = plugin_class(self.AD, name, self.config[name])
                        if not isinstance(plugin, PluginBase):
                            raise ade.PluginTypeError(cfg.type, name)
                    except Exception as e:
                        raise ade.PluginCreateError(cfg.type, name) from e

                    namespace = plugin.config.namespace
                    match self.plugin_objs.get(namespace):
                        case None:
                            pass # This means the namespace is not already taken, which is good
                        case {"object": PluginBase(name=str(existing_plugin))}:
                            raise ade.PluginNamespaceError(name, namespace, existing_plugin)

                    self._register_plugin(name, plugin, namespace)

                    if self.AD.apps_enabled:
                        # Create app entry for the plugin so we can listen_state/event
                        self.AD.app_management.add_plugin_object(name, plugin)

                    task = self.AD.create_task(plugin.get_updates(), name=f"plugin.get_updates for {name}")
                    self._plugin_tasks[name] = task
                except ade.AppDaemonException as e:
                    ade.user_exception_block(self.error, e, self.AD.app_dir, f"Plugin failure for '{name}'")
                except Exception:
                    self.logger.error("-" * 60)
                    self.logger.error("error loading plugin: %s - ignoring", name)
                    self.logger.error("-" * 60)
                    self.logger.error(traceback.format_exc())
                    self.logger.error("-" * 60)

    def _register_plugin(self, name: str, plugin: PluginBase, namespace: str) -> None:
        """Records an instantiated plugin in ``plugin_objs`` and seeds its state-refresh timestamp.
        """
        self.plugin_objs[namespace] = {"object": plugin, "active": True, "name": name}
        self._administrative_intent[name] = "connected"
        self._connection_status[name] = "connecting"
        # Seed the refresh timestamp directly instead of via sched.get_now_sync(), which is
        # deprecated-datetime based; only the elapsed delta is ever compared, so a naive UTC now
        # is equivalent to what refresh_update_time records later
        self.last_plugin_state[name] = datetime.datetime.now(tz=datetime.timezone.utc)

    def _plugin_entry(self, name: str) -> tuple[str, dict] | None:
        for namespace, entry in self.plugin_objs.items():
            if isinstance(entry, dict) and entry.get("name") == name:
                return namespace, entry
        return None

    def get_plugin_generation(self, name: str) -> str | None:
        found = self._plugin_entry(name)
        if found is None:
            return None
        plugin = found[1].get("object")
        return getattr(plugin, "generation", None)

    def require_plugin_generation(self, name: str, generation: str) -> PluginBase:
        found = self._plugin_entry(name)
        if found is None:
            raise RuntimeError(f"Plugin '{name}' is no longer registered")
        plugin = found[1].get("object")
        if not isinstance(plugin, PluginBase) or plugin.generation != generation:
            raise RuntimeError(f"Plugin generation for '{name}' is no longer active")
        return plugin

    def get_plugin_status(self, name: str) -> dict[str, Any]:
        found = self._plugin_entry(name)
        if found is None:
            cfg = self.config.get(name)
            return {
                "name": name,
                "registered": False,
                "intent": self._administrative_intent.get(name, "connected"),
                "connection": "unknown",
                "ready": False,
                "generation": None,
                "config_revision": getattr(cfg, "_lifecycle_revision", None) if cfg is not None else None,
            }
        namespace, entry = found
        plugin = entry.get("object")
        status = self._connection_status.get(name)
        if status is None:
            status = "connected" if entry.get("active") else "disconnected"
        return {
            "name": name,
            "registered": True,
            "intent": self._administrative_intent.get(name, "connected"),
            "connection": status,
            "ready": isinstance(plugin, PluginBase) and plugin.is_ready,
            "generation": getattr(plugin, "generation", None),
            "config_revision": getattr(getattr(plugin, "config", None), "_lifecycle_revision", None),
            "namespace": namespace,
        }

    def get_plugin_lifecycle_operation(self, operation_id: str) -> PluginLifecycleOperation | None:
        for operation in self._active_plugin_lifecycle_operations.values():
            if operation.id == operation_id:
                return operation
        return next(
            (operation for operation in reversed(self._plugin_lifecycle_operations) if operation.id == operation_id),
            None,
        )

    async def submit_plugin_lifecycle(
        self,
        name: str,
        requested: Literal["disconnect", "reconnect", "restart"],
        *,
        generation: str | None = None,
        operation_id: str | None = None,
    ) -> PluginLifecycleOperation:
        operation_id = operation_id or uuid.uuid4().hex
        if self.AD.stopping:
            operation = PluginLifecycleOperation(name, requested, generation or "", operation_id)
            operation.status = "blocked"
            operation.diagnostic = "RuntimeShuttingDown"
            self._plugin_lifecycle_operations.append(operation)
            self.logger.warning("Rejecting plugin %s for '%s' during runtime shutdown", requested, name)
            return operation
        existing = self.get_plugin_lifecycle_operation(operation_id)
        if existing is not None:
            if existing.target == name and existing.requested == requested:
                return existing
            raise RuntimeError("The plugin lifecycle operation identifier is already in use")

        found = self._plugin_entry(name)
        if found is None:
            operation = PluginLifecycleOperation(name, requested, generation or "", operation_id)
            operation.status = "failed"
            operation.diagnostic = "PluginNotFound"
            self._plugin_lifecycle_operations.append(operation)
            return operation

        _, entry = found
        plugin = entry.get("object")
        if not isinstance(plugin, PluginBase):
            operation = PluginLifecycleOperation(name, requested, generation or "", operation_id)
            operation.status = "failed"
            operation.diagnostic = "PluginUnavailable"
            self._plugin_lifecycle_operations.append(operation)
            return operation

        if generation is not None and generation != plugin.generation:
            operation = PluginLifecycleOperation(name, requested, plugin.generation, operation_id)
            operation.status = "conflict"
            operation.diagnostic = "StalePluginGeneration"
            self._plugin_lifecycle_operations.append(operation)
            return operation

        active = self._active_plugin_lifecycle_operations.get(name)
        if active is not None and active.status in {"pending", "running"}:
            operation = PluginLifecycleOperation(name, requested, plugin.generation, operation_id)
            operation.status = "conflict"
            operation.diagnostic = "PluginLifecycleInProgress"
            self._plugin_lifecycle_operations.append(operation)
            return operation

        lock = self._plugin_lifecycle_locks.setdefault(name, asyncio.Lock())
        operation = PluginLifecycleOperation(name, requested, plugin.generation, operation_id)
        operation.status = "running"
        self._active_plugin_lifecycle_operations[name] = operation
        self._plugin_lifecycle_operations.append(operation)

        async def execute() -> None:
            async with lock:
                try:
                    if self.AD.stopping:
                        operation.status = "blocked"
                        operation.diagnostic = "RuntimeShuttingDown"
                        return
                    if requested == "disconnect":
                        await self._disconnect_plugin(name, plugin)
                        operation.status = "succeeded"
                        operation.result_generation = plugin.generation
                    elif requested == "reconnect":
                        if self._administrative_intent.get(name) == "disconnected":
                            await self._reconnect_plugin(name, plugin)
                        else:
                            operation.status = "conflict"
                            operation.diagnostic = "PluginNotAdministrativelyDisconnected"
                    else:
                        if self._administrative_intent.get(name) == "disconnected":
                            operation.status = "blocked"
                            operation.diagnostic = "PluginAdministrativelyDisconnected"
                        else:
                            await self._restart_plugin(name, plugin)
                except asyncio.CancelledError:
                    operation.status = "cancelled"
                    raise
                except Exception as error:
                    operation.status = "failed"
                    operation.diagnostic = type(error).__name__[:80]
                    self.logger.exception("Plugin lifecycle operation failed for '%s'", name)

        self.AD.create_task(execute(), name=f"plugin lifecycle {name}")
        return operation

    async def _disconnect_plugin(self, name: str, plugin: PluginBase) -> None:
        found = self._plugin_entry(name)
        if found is None or found[1].get("object") is not plugin:
            raise RuntimeError("Plugin generation changed")

        if self.AD.apps_enabled:
            stopped_successfully, _ = await self.AD.app_management.stop_plugin_affected_apps(name)
            if not stopped_successfully:
                raise RuntimeError("AffectedApplicationTerminationFailed")

        self._administrative_intent[name] = "disconnected"
        self._connection_status[name] = "disconnecting"
        plugin.request_administrative_disconnect()
        await plugin.administrative_disconnect_transport()
        plugin.ready_event.clear()
        found[1]["active"] = False
        self._connection_status[name] = "disconnected"
        await self.notify_plugin_stopped(name, plugin.namespace)
        self.logger.info("Administrative plugin disconnect completed for '%s'", name)

    async def _reconnect_plugin(self, name: str, plugin: PluginBase) -> None:
        found = self._plugin_entry(name)
        if found is None or found[1].get("object") is not plugin:
            raise RuntimeError("Plugin generation changed")

        self._administrative_intent[name] = "connected"
        self._connection_status[name] = "reconnecting"
        plugin.request_administrative_reconnect()
        reconnect = getattr(plugin, "administrative_reconnect_transport", None)
        if callable(reconnect):
            await reconnect()
        task = self._plugin_tasks.get(name)
        if task is None or task.done():
            task = self.AD.create_task(plugin.get_updates(), name=f"plugin.get_updates for {name}")
            self._plugin_tasks[name] = task
        self.logger.info("Administrative plugin reconnect requested for '%s'", name)

    async def _restart_plugin(self, name: str, plugin: PluginBase) -> None:
        cfg = self.config.get(name)
        if cfg is None:
            raise RuntimeError("Plugin configuration unavailable")
        found = self._plugin_entry(name)
        if found is None or found[1].get("object") is not plugin:
            raise RuntimeError("Plugin generation changed")

        old_namespaces = [ns for ns, entry in self.plugin_objs.items() if entry.get("name") == name]
        old_active = {ns: self.plugin_objs[ns].get("active", True) for ns in old_namespaces}
        plugin.request_administrative_disconnect()
        for namespace in old_namespaces:
            self.plugin_objs[namespace]["active"] = False
        try:
            if self.AD.apps_enabled:
                stopped_successfully, _ = await self.AD.app_management.stop_plugin_affected_apps(name)
                if not stopped_successfully:
                    raise RuntimeError("AffectedApplicationTerminationFailed")
        except BaseException:
            plugin.request_administrative_reconnect()
            for namespace, active in old_active.items():
                if self.plugin_objs.get(namespace, {}).get("object") is plugin:
                    self.plugin_objs[namespace]["active"] = active
            raise

        old_was_ready = plugin.is_ready
        retained_subscription_owners = (
            {
                topic: set(owners)
                for topic, owners in plugin.subscription_owners.items()
            }
            if hasattr(plugin, "subscription_owners")
            else None
        )
        configured_topics = list(getattr(cfg, "client_topics", []))
        self._connection_status[name] = "reconnecting"
        await plugin.administrative_disconnect_transport()

        task = self._plugin_tasks.get(name)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=1)
            except asyncio.TimeoutError as error:
                raise RuntimeError("PluginOutstandingManagedWork") from error
            except asyncio.CancelledError:
                pass

        self.AD.services.clear_plugin_services(plugin)

        module = importlib.import_module(cfg.plugin_module)
        plugin_class: Type[PluginBase] = getattr(module, cfg.plugin_class)
        replacement = plugin_class(self.AD, name, cfg)
        if not isinstance(replacement, PluginBase):
            raise RuntimeError("Plugin type validation failed")
        if old_was_ready:
            replacement.first_time = False
        if isinstance(retained_subscription_owners, dict) and hasattr(replacement, "subscription_owners"):
            rebuilt: dict[str, set[tuple[str, str]]] = {}
            for topic in configured_topics:
                owners = set(retained_subscription_owners.get(topic, set()))
                owners = {
                    (owner_kind, owner_id)
                    for owner_kind, owner_id in owners
                    if owner_kind != "plugin"
                }
                owners.add(("plugin", replacement.generation))
                rebuilt[topic] = owners
            for topic, owners in retained_subscription_owners.items():
                retained_owners = {
                    (owner_kind, replacement.generation if owner_kind == "plugin" else owner_id)
                    for owner_kind, owner_id in owners
                    if owner_kind in {"app", "plugin"}
                }
                if retained_owners:
                    rebuilt.setdefault(topic, set()).update(retained_owners)
            replacement.subscription_owners = rebuilt

        for namespace in old_namespaces:
            self.plugin_objs[namespace] = {"object": replacement, "active": False, "name": name}
        self.last_plugin_state[name] = datetime.datetime.now(tz=datetime.timezone.utc)
        self._administrative_intent[name] = "connected"
        self._connection_status[name] = "reconnecting"

        if self.AD.apps_enabled:
            self.AD.app_management.add_plugin_object(name, replacement)
        task = self.AD.create_task(replacement.get_updates(), name=f"plugin.get_updates for {name}")
        self._plugin_tasks[name] = task
        self.logger.info("Plugin restart instance created for '%s'", name)

    @property
    def plugin_dir(self) -> Path:
        """Built-in plugin base directory"""
        return Path(__file__).parent / "plugins"

    @property
    def plugin_paths(self) -> list[Path]:
        """Paths to the built-in plugins"""
        return [d for d in self.plugin_dir.iterdir() if d.is_dir() and not d.name.startswith("_")]

    @property
    def plugin_names(self) -> set[str]:
        """Names of the built-in plugins"""
        return set(p.name.lower() for p in self.plugin_paths)

    @property
    def namespaces(self) -> list[str]:
        return self.AD.namespaces

    async def stop(self):
        """Stops all the plugins and clears the callbacks for them.

        This needs to be async in order to wait for the apps to all be cleared before stopping the plugins.
        """
        self.logger.debug("Stopping plugins")
        errors: list[str] = []
        for plugin, cfg in self.plugin_objs.items():
            match cfg:
                case {"object": PluginBase() as plugin, "name": str() as name}:
                    stop_func = getattr(plugin, "stop", None)
                    if not callable(stop_func):
                        if stop_func is not None:
                            self.logger.warning("Plugin '%s' has an invalid stop() method", stop_func)
                        continue

                    self.logger.debug("Stopping plugin '%s'", name)
                    try:
                        if asyncio.iscoroutinefunction(stop_func):
                            await stop_func()
                        else:
                            await self.AD.loop.run_in_executor(self.AD.executor, stop_func)
                    except Exception:
                        self.logger.error("-" * 60)
                        self.logger.error("Error stopping plugin: %s - continuing shutdown", name)
                        self.logger.error("-" * 60)
                        self.logger.error(traceback.format_exc())
                        self.logger.error("-" * 60)
                        errors.append(name)

                    await self.AD.callbacks.clear_callbacks(name)
                    self.AD.futures.cancel_futures(name)
        tasks = {task for task in self._plugin_tasks.values() if not task.done()}
        for task in tasks:
            task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=2)
            if pending:
                errors.append("plugin tasks")
        if errors:
            raise RuntimeError(f"Plugin shutdown is incomplete ({len(errors)} failures)")
        self.logger.info("All plugins stopped gracefully")

    def run_plugin_utility(self):
        for plugin in self.plugin_objs:
            if hasattr(self.plugin_objs[plugin]["object"], "utility"):
                self.plugin_objs[plugin]["object"].utility()

    async def get_plugin_perf_data(self):
        # Grab stats every 10th time we are called (this will be roughly a 10 second average)
        self.perf_count += 1

        if self.perf_count < 10:
            return

        self.perf_count = 0

        for plugin in self.plugin_objs:
            instance = self.plugin_objs[plugin]["object"]
            if isinstance(instance, PluginBase) and instance.payload_metrics_supported:
                instance.sample_payload(
                    monotonic(),
                    datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    self.AD.config.utility_delay.total_seconds() * 10,
                )
            if hasattr(self.plugin_objs[plugin]["object"], "perf_data"):
                p_data = await self.plugin_objs[plugin]["object"].perf_data()
                await self.AD.state.set_state(
                    "plugin",
                    "admin",
                    f"plugin.{self.get_plugin_from_namespace(plugin)}",
                    bytes_sent_ps=round(p_data["bytes_sent"] / p_data["duration"], 1),
                    bytes_recv_ps=round(p_data["bytes_recv"] / p_data["duration"], 1),
                    requests_sent_ps=round(p_data["requests_sent"] / p_data["duration"], 1),
                    updates_recv_ps=round(p_data["updates_recv"] / p_data["duration"], 1),
                )

    def process_meta(self, meta: dict, name: str):
        """Looks for certain keys in the metadata dict to override ones in the
        original AD config. For example, latitude and longitude from a Hass plugin
        """
        if meta is not None:
            for key in self.required_meta:
                if getattr(self.AD, key) is None:
                    if key in meta:
                        # We have a value so override
                        setattr(self.AD.config, key, meta[key])
                        self.logger.info(f"Overrode {key} in AD config from plugin {name}")

    def get_plugin_cfg(self, plugin: str) -> PluginConfig:
        return self.config[plugin]

    def get_plugin_object(self, namespace: str) -> PluginBase | None:
        if not (plugin := self.plugin_objs.get(namespace)):
            for _, cfg in self.config.items():
                if namespace in cfg.namespaces:
                    plugin = self.plugin_objs[namespace]
                    break
            else:
                plugin = {}

        return plugin.get("object")

    def get_plugin_from_namespace(self, namespace: str) -> str:
        """Gets the name of the plugin that's associated with the given namespace.

        This function is needed because plugins can have multiple namespaces associated with them.
        """
        for name, cfg in self.config.items():
            if namespace == cfg.namespace or namespace in cfg.namespaces:
                return name
            elif namespace not in self.config and namespace == "default":
                return name
        else:
            raise NameError(f"Bad namespace: {namespace}")

    def any_plugin_inactive(self) -> bool:
        """Whether any configured plugin is currently marked inactive."""
        return any(not plugin_cfg.get("active", True) for plugin_cfg in self.plugin_objs.values())

    async def notify_plugin_stopped(self, name: str, namespace: str):
        self.plugin_objs[namespace]["active"] = False
        if self.AD.stopping:
            self._connection_status[name] = "stopped"
            return
        if self._administrative_intent.get(name) == "disconnected":
            self._connection_status[name] = "disconnected"
        else:
            self._connection_status[name] = "reconnecting"
        data = {"event_type": "plugin_stopped", "data": {"name": name}}
        await self.AD.events.process_event(namespace, data)
        self.AD.create_task(
            self.AD.app_management.check_app_updates(
                plugin_ns=namespace,
                mode=UpdateMode.PLUGIN_FAILED,
            )
        )

    def get_plugin_meta(self, namespace: str) -> dict:
        return self.plugin_meta.get(namespace, {})


    def _ready_events(self) -> Generator[tuple[str, asyncio.Event]]:
        for plugin_cfg in self.plugin_objs.values():
            match plugin_cfg:
                case {"object": PluginBase(name=str(name), ready_event=asyncio.Event() as event)}:
                    yield name, event


    async def wait_for_plugins(self, timeout: float | None = None):
        """Waits for the user-configured plugin startup conditions.

        Specifically, this waits for each of their ready events
        """
        self.logger.info("Waiting for plugins to be ready")
        wait_tasks = [
            self.AD.create_task(event.wait(), name=f"waiting for {plugin_name} to be ready")
            for plugin_name, event in self._ready_events()
        ]
        if wait_tasks:
            readiness = self.AD.create_task(
                asyncio.wait(wait_tasks, timeout=timeout, return_when=asyncio.ALL_COMPLETED),
                name="waiting for all plugins to be ready",
            )

            early_stop = self.AD.create_task(self.AD.stop_event.wait(), name="waiting for appdaemon to stop")
            await self.AD.create_task(
                asyncio.wait((readiness, early_stop), timeout=timeout, return_when=asyncio.FIRST_COMPLETED),
                name="waiting for plugins or stop event",
            )
            if self.AD.stopping:
                self.logger.info("AppDaemon stopping before all plugins ready, cancelling readiness waits")
                for task in wait_tasks:
                    task.cancel()
                return
        self.logger.info("All plugins ready")

    def get_config_for_namespace(self, namespace: str) -> PluginConfig:
        plugin_name = self.get_plugin_from_namespace(namespace)
        return self.config[plugin_name]

    @property
    def active_plugins(self) -> Generator[tuple[PluginBase, PluginConfig], None, None]:
        for namespace, plugin_cfg in self.plugin_objs.items():
            match plugin_cfg:
                case {"object": PluginBase() as obj, "active": True}:
                    cfg = self.get_config_for_namespace(namespace)
                    yield obj, cfg

    async def refresh_update_time(self, plugin_name: str):
        """Updates the internal time for when the plugin's state was last updated"""
        self.last_plugin_state[plugin_name] = await self.AD.sched.get_now()

    async def time_since_plugin_update(self, plugin_name: str) -> datetime.timedelta:
        return await self.AD.sched.get_now() - self.last_plugin_state[plugin_name]

    async def update_plugin_state(self):
        for plugin, cfg in self.active_plugins:
            elapsed = await self.time_since_plugin_update(plugin.name)
            if elapsed > cfg.refresh_delay:
                self.logger.debug(f"Refreshing {plugin.name}[{cfg.type}] state")
                if cfg.namespaces:
                    ns = [cfg.namespace] + cfg.namespaces
                else:
                    ns = cfg.namespace
                revisions = (
                    {namespace: self.AD.state.get_namespace_state_revisions(namespace) for namespace in ns}
                    if isinstance(ns, list)
                    else self.AD.state.get_namespace_state_revisions(ns)
                )
                try:
                    state = await asyncio.wait_for(
                        plugin.get_complete_state(),
                        timeout=cfg.refresh_timeout.total_seconds(),
                    )
                except asyncio.TimeoutError:
                    self.logger.warning(
                        "Timeout refreshing %s state - retrying in %s seconds",
                        plugin.name,
                        cfg.refresh_delay.total_seconds(),
                    )
                except Exception:
                    self.logger.warning(
                        "Unexpected error refreshing %s state - retrying in in %s seconds",
                        plugin.name,
                        cfg.refresh_delay.total_seconds(),
                    )
                else:
                    if state is not None:
                        self.AD.state.update_namespace_state(ns, state, revisions=revisions)
                finally:
                    await self.refresh_update_time(plugin.name)

    def required_meta_check(self):
        OK = True
        for key in self.required_meta:
            if getattr(self.AD, key) is None:
                # No value so bail
                self.logger.error("Required attribute not set or obtainable from any plugin: %s", key)
                OK = False
        return OK

    def get_plugin_api(self, plugin_name: str, app_cfg: AppConfig) -> "ADAPI | None":
        if plugin_cfg := self.config.get(plugin_name):
            module = importlib.import_module(plugin_cfg.api_module)
            api_class: Type["ADAPI"] = getattr(module, plugin_cfg.api_class)
            api = api_class(self.AD, app_cfg)
            api.set_namespace(plugin_cfg.namespace)
            return api
        else:
            self.logger.warning("Unknown Plugin Configuration in get_plugin_api()")
