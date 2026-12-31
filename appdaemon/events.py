import datetime
import traceback
import uuid
import weakref
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass
from logging import CRITICAL, Logger
from typing import TYPE_CHECKING, Any, Protocol

from .plugin_management import PluginBase
from .authorization import is_administrative_event
from .runtime_activity import EVENTS, STATE_EVENTS
from .utils import convert_json, parse
from .utils.functools import _sanitize_kwargs
from .utils.log_context import log_event_app, log_event_processing
from .utils.misc import callback_kwargs_metadata

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


class EventCallback(Protocol):
    def __call__(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None: ...


class _StateWrittenEvent(dict[str, Any]):
    """Mark a local state replay without changing the event payload."""


class _InstrumentationStateEvent(_StateWrittenEvent):
    """Mark a core instrumentation publication without changing its payload."""


@dataclass(frozen=True, eq=False)
class ExternalEventProducer:
    """Trusted handle for emitting one explicitly classified general event."""

    _events: "Events"
    namespace: str
    event: str

    async def emit(self, data: dict[str, Any], *, _raise_errors: bool = False) -> None:
        await self._events.process_event(
            self.namespace, {"event_type": self.event, "data": data}, _external_producer=self, _raise_errors=_raise_errors
        )


class Events:
    """Subsystem container for handling all events"""

    AD: "AppDaemon"
    """Reference to the top-level AppDaemon container object
    """
    logger: Logger
    """Standard python logger named ``AppDaemon._events``
    """

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.logger = ad.logging.get_child("_events")
        self._external_event_producers: weakref.WeakSet[ExternalEventProducer] = weakref.WeakSet()

    def register_external_event(self, namespace: str, event: str) -> ExternalEventProducer:
        """Classify events emitted through the returned trusted producer handle."""
        if not isinstance(namespace, str) or not namespace or not isinstance(event, str) or not event:
            raise ValueError("An exact namespace and event type are required")
        if "*" in namespace or "*" in event or is_administrative_event(namespace, event) or event == "state_changed":
            raise ValueError("Administrative, state, log, and wildcard events cannot be classified as general events")
        producer = ExternalEventProducer(self, namespace, event)
        self._external_event_producers.add(producer)
        return producer

    def is_classified_producer(self, producer: object, namespace: str, event: str) -> bool:
        return (
            isinstance(producer, ExternalEventProducer)
            and producer in self._external_event_producers
            and producer.namespace == namespace
            and producer.event == event
        )

    async def add_event_callback(
        self,
        name: str,
        namespace: str,
        cb: Callable,
        event: str | Iterable[str] | None = None,
        timeout: str | int | float | datetime.timedelta | None = None,
        oneshot: bool = False,
        pin: bool | None = None,
        pin_thread: int | None = None,
        kwargs: dict[str, Any] | None = None, # Intentionally not expanding the kwargs here so that there are no name clashes
        objectid: str | None = None,
    ) -> str | list[str] | None:
        """Add an event callback to AppDaemon's internal dicts.

        Uses the internal callback lock to ensure that the callback is added in a thread-safe manner, and adds an entity
        in the admin namespace to track the callback.

        Includes a feature to automatically cancel the callback after a timeout, if specified.

        Args:
            name (str): Name of the app registering the callback. This is important because all callbacks have to be
                associated with an app.
            namespace (str): Namespace to listen for the event in. All events are fired in a namespace, and this will
                only listen for events in that namespace.
            cb (Callable): Callback function.
            event (str | Iterable[str]): Name of the event.
            timeout (int, optional):
            oneshot (bool, optional): If ``True``, the callback will be removed after it is executed once. Defaults to
                ``False``.
            kwargs: List of values to filter on, and additional arguments to pass to the callback.

        Returns:
            ``None`` or the reference to the callback handle.
        """
        # Create the default kwargs dict
        kwargs = {} if kwargs is None else kwargs
        objectid = self.AD.app_management.capture_app_generation(name, objectid)

        if oneshot: # this is still a little awkward, but it works until this can be refactored
            # This needs to be in the kwargs dict here that gets passed around later, so that the dispatcher knows to
            # cancel the callback after the first run.
            kwargs["oneshot"] = oneshot

        pin, pin_thread = self.AD.threading.determine_thread(name, pin, pin_thread)

        async with self.AD.callbacks.callbacks_lock:
            objectid = self.AD.app_management.capture_app_generation(name, objectid)
            if name not in self.AD.callbacks.callbacks:
                self.AD.callbacks.callbacks[name] = {}
            handle = uuid.uuid4().hex
            self.AD.callbacks.callbacks[name][handle] = {
                "name": name,
                "id": objectid,
                "type": "event",
                "function": cb,
                "namespace": namespace,
                "event": event,
                "pin_app": pin,
                "pin_thread": pin_thread,
                "kwargs": kwargs,
            }

        # Automatically cancel the callback after a timeout
        if timeout is not None:
            exec_time = await self.AD.sched.get_now() + parse.parse_timedelta(timeout)
            kwargs["__timeout"] = await self.AD.sched.insert_schedule(
                name=name,
                aware_dt=exec_time,
                callback=None,
                repeat=False,
                type_=None,
                objectid=objectid,
                __event_handle=handle,
            )

        await self.AD.state.add_entity(
            namespace="admin",
            entity=f"event_callback.{handle}",
            state="active",
            attributes={
                "app": name,
                "event_name": event,
                "function": cb.__name__,
                "pinned": pin,
                "pinned_thread": pin_thread,
                "fired": 0,
                "executed": 0,
                "kwargs": callback_kwargs_metadata(kwargs),
            },
        )
        return handle

    async def cancel_event_callback(self, name: str, handle: str, *, silent: bool = False):
        """Cancels an event callback.

        Args:
            name (str): Name of the app that registered the callback.
            handle (str): Handle produced by ``listen_event()`` when creating the callback.

        Returns:
            None.

        """

        executed = False

        async with self.AD.callbacks.callbacks_lock:
            if name in self.AD.callbacks.callbacks and handle in self.AD.callbacks.callbacks[name]:
                del self.AD.callbacks.callbacks[name][handle]
                await self.AD.state.remove_entity("admin", f"event_callback.{handle}")
                executed = True

            if name in self.AD.callbacks.callbacks and self.AD.callbacks.callbacks[name] == {}:
                del self.AD.callbacks.callbacks[name]

        if not executed and not silent:
            self.logger.warning(
                f"Invalid callback handle '{handle}' in cancel_event_callback() from app {name}"
            )

        return executed

    async def info_event_callback(self, name: str, handle: str):
        """Gets the information of an event callback.

        Args:
            name (str): Name of the app or subsystem.
            handle (str): Previously supplied handle for the callback.

        Raises:
            ValueError: an invalid name or handle was provided

        Returns:
            A dictionary of callback entries or rise a ``ValueError`` if an invalid handle is provided.

        """

        async with self.AD.callbacks.callbacks_lock:
            if name in self.AD.callbacks.callbacks and handle in self.AD.callbacks.callbacks[name]:
                callback = self.AD.callbacks.callbacks[name][handle]
                return callback["event"], callback["kwargs"].copy()
            else:
                raise ValueError(f"Invalid handle: {handle}")

    async def fire_event(self, namespace: str, event: str, **kwargs: Any) -> dict[str, Any] | None:
        """Fires an event.

        If the namespace does not have a plugin associated with it, the event will be fired locally.
        If a plugin is associated, the firing of the event will be delegated to the plugin, under the
        understanding that when the event is fired, the plugin will notify appdaemon that it occurred,
        usually via the system the plugin is communicating with.

        Args:
            namespace (str): Namespace for the event to be fired in.
            event (str): Name of the event.
            **kwargs: Arguments to associate with the event.

        Returns:
            None.

        """

        self.logger.debug("fire_plugin_event() %s %s %s", namespace, event, kwargs)
        match self.AD.plugins.get_plugin_object(namespace):
            case PluginBase() as plugin if hasattr(plugin, "fire_plugin_event"):
                # In the case that the namespace has a PluginBase associated (both Hass and MQTT plugins do), we check
                # that the plugin actually has a method called `fire_plugin_event`. If both of these conditions are met,
                # we call that method to fire the event, and assume that the plugin when the plugin fires the event, it
                # will make it back to AppDaemon via the normal plugin event processing mechanism.
                return await plugin.fire_plugin_event(event, namespace, **kwargs)
            case _:
                # If anything else comes out of get_plugin_object, we assume that the namespace does not have a plugin
                # associated with it, and we can fire the event locally.
                # This is the case for the admin namespace, and any other namespaces that do not have a plugin.
                return await self.AD.events.process_event(namespace, {"event_type": event, "data": kwargs})

    async def process_event(
        self, namespace: str, data: dict[str, Any], *, _external_producer: ExternalEventProducer | None = None, _raise_errors: bool = False
    ):
        """Processes an event that has been received either locally or from a plugin.

        Args:
            namespace (str): Namespace the event was fired in.
            data: Data associated with the event.

        Returns:
            None.

        """

        token = None
        if isinstance(data, dict) and data.get("event_type") == "__AD_LOG_EVENT":
            token = log_event_processing.set(log_event_processing.get() or (CRITICAL, CRITICAL))
        try:
            state_written = isinstance(data, _StateWrittenEvent)
            instrumentation = isinstance(data, _InstrumentationStateEvent)
            if state_written:
                data = dict(data)
            # if data["event_type"] == "__AD_ENTITY_REMOVED":
            #    print("process event")

            event_type = data["event_type"]
            self.logger.debug("Event type: %s:", event_type)
            if (
                namespace != "admin"
                and (activity := self.AD.activity).active
                and isinstance(event_type, str)
                and event_type not in {
                    "state_changed",
                    "appd_started", "appd_stopped", "plugin_started", "plugin_stopped",
                    "service_registered", "service_deregistered",
                }
                and not event_type.startswith("__AD_")
            ):
                activity.record(EVENTS)
            # self.logger.debug(data["data"])

            # Kick the scheduler so it updates it's clock
            if self.AD.sched is not None and self.AD.sched.realtime is False and namespace != "admin":
                await self.AD.sched.kick()

            if data["event_type"] == "state_changed":
                if "entity_id" in data["data"] and "new_state" in data["data"]:
                    if data["data"]["new_state"] is None:
                        # most likely it is a deleted entity
                        entity_id = data["data"]["entity_id"]
                        await self.AD.state.remove_entity_simple(namespace, entity_id)
                        return

                    entity_id = data["data"]["entity_id"]

                    if not state_written:
                        self.AD.state.set_state_simple(namespace, entity_id, data["data"]["new_state"])

                    if self.AD.apps_enabled and namespace != "admin":
                        await self.AD.state.process_state_callbacks(namespace, data)
                else:
                    self.logger.warning("Malformed 'state_changed' event: %s", data["data"])
                    return

            # Check for log callbacks and exit to prevent loops
            if data["event_type"] == "__AD_LOG_EVENT":
                if await self.has_log_callback(data["data"]["app_name"]):
                    self.logger.debug("Discarding event for loop avoidance")
                    return

                await self.AD.logging.process_log_callbacks(namespace, data)

            if self.AD.apps_enabled:  # and namespace != "admin":
                # Process callbacks
                await self.process_event_callbacks(namespace, data)

            unchanged_state = None
            if (
                data["event_type"] == "state_changed"
                and not instrumentation
                and (activity := self.AD.activity).active
                and "old_state" in data["data"]
            ):
                unchanged_state = data["data"]["new_state"] == data["data"]["old_state"]
                if not unchanged_state:
                    activity.record(STATE_EVENTS)

            #
            # Send to the stream
            #

            if self.AD.http is not None:
                # Short-circuit when nobody is subscribed to /stream. The
                # deepcopy below exists only to feed stream_update, and
                # ADStream.process_event is itself a no-op when handlers
                # is empty. When no clients are connected this branch was
                # the dominant CPU cost in our deployment.
                stream = getattr(self.AD.http, "stream", None)
                if stream is not None and not stream.handlers:
                    return

                if data["event_type"] == "state_changed":
                    if unchanged_state is None:
                        unchanged_state = data["data"]["new_state"] == data["data"]["old_state"]
                    if unchanged_state:
                        # Nothing changed so don't send
                        return

                # take a copy without TS if present as it breaks deepcopy and jason
                if "ts" in data["data"]:
                    ts = data["data"].pop("ts")
                    mydata = deepcopy(data)
                    data["data"]["ts"] = ts
                else:
                    mydata = deepcopy(data)

                if _external_producer is None:
                    await self.AD.http.stream_update(namespace, mydata)
                else:
                    await self.AD.http.stream_update(namespace, mydata, producer=_external_producer)

        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error during process_event()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error(convert_json(data, indent=4))
            self.logger.error("-" * 60)
            if _raise_errors:
                raise
        finally:
            if token is not None:
                log_event_processing.reset(token)

    async def has_log_callback(self, name: str):
        """Returns ``True`` if the app has a log callback, ``False`` otherwise.

        Used to prevent callback loops. In the calling logic, if this function returns
        ``True`` the resulting logging event will be suppressed.

        Args:
            name (str): Name of the app.

        """

        has_log_callback = False
        if name == "AppDaemon._stream":
            has_log_callback = True
        else:
            async with self.AD.callbacks.callbacks_lock:
                for callback in self.AD.callbacks.callbacks:
                    for _uuid in self.AD.callbacks.callbacks[callback]:
                        cb = self.AD.callbacks.callbacks[callback][_uuid]
                        if cb["name"] == name and cb["type"] == "event" and cb["event"] == "__AD_LOG_EVENT":
                            has_log_callback = True
                        elif cb["name"] == name and cb["type"] == "log":
                            has_log_callback = True

        return has_log_callback

    async def process_event_callbacks(self, namespace: str, data: dict[str, Any]) -> None:
        """Processes a pure event callback.

        Locate any callbacks that may be registered for this event, check for filters and if appropriate,
        dispatch the event for further checking and eventual action.

        Args:
            namespace (str): Namespace of the event.
            data: Data associated with the event.

        Returns:
            None.

        """

        from appdaemon.stream.state_security import external_event
        self.logger.debug("process_event_callbacks() %s %s", namespace, external_event({**data, "namespace": namespace}))

        removes = []
        async with self.AD.callbacks.callbacks_lock:
            for name in self.AD.callbacks.callbacks.keys():
                for uuid_ in self.AD.callbacks.callbacks[name]:
                    callback = self.AD.callbacks.callbacks[name][uuid_]
                    if callback["namespace"] == namespace or callback["namespace"] == "global" or namespace == "global":
                        #
                        # Check for either a blank event (for all events)
                        # Or the event is a match
                        # But don't allow a global listen for any system events (events that start with __)
                        #
                        if "event" in callback and (
                            (callback["event"] is None and data["event_type"][:2] != "__")
                            or data["event_type"] == callback["event"]
                        ):
                            # Check any filters

                            _run = True
                            for key in callback["kwargs"]:
                                if key in data["data"]:
                                    event_val = data["data"][key]
                                    match_val = callback["kwargs"][key]

                                    if callable(match_val):
                                        token = log_event_app.set(callback["name"]) if log_event_processing.get() else None
                                        try:
                                            matches = match_val(event_val)
                                        finally:
                                            if token is not None:
                                                log_event_app.reset(token)
                                        if matches is not True:
                                            _run = False
                                    elif match_val != event_val:
                                        _run = False

                            if data["event_type"] == "__AD_LOG_EVENT":
                                if (
                                    "log" in callback["kwargs"]
                                    and callback["kwargs"]["log"] != data["data"]["log_type"]
                                ):
                                    _run = False

                            if _run:
                                if name in self.AD.app_management.objects:
                                    executed = await self.AD.threading.dispatch_worker(
                                        name,
                                        {
                                            "id": uuid_,
                                            "name": name,
                                            "objectid": callback["id"],
                                            "type": "event",
                                            "event": data["event_type"],
                                            "function": callback["function"],
                                            "data": data["data"],
                                            "pin_app": callback["pin_app"],
                                            "pin_thread": callback["pin_thread"],
                                            "kwargs": callback["kwargs"],
                                        },
                                    )

                                    # Remove the callback if appropriate
                                    if executed is True:
                                        remove = callback["kwargs"].get("oneshot", False)
                                        if remove is True:
                                            removes.append({"name": name, "uuid": uuid_})

                                        # remove timer if appropriate
                                        timeout = callback["kwargs"].get("__timeout")
                                        if timeout is not None and self.AD.sched.timer_running(name, timeout):
                                            # means its still running so got to cancel it
                                            await self.AD.sched.cancel_timer(name, timeout, False)

        for remove in removes:
            await self.cancel_event_callback(remove["name"], remove["uuid"])

    async def event_services(self, namespace, domain, service, kwargs):
        if "event" in kwargs:
            event = kwargs["event"]
            del kwargs["event"]
            await self.fire_event(namespace, event, **kwargs)
        else:
            self.logger.warning("Malformed 'fire_event' service call, as no event given")

    @staticmethod
    def sanitize_event_kwargs(app, kwargs):
        kwargs_copy = kwargs.copy()
        return _sanitize_kwargs(kwargs_copy, ["__silent", "pin_app"])
