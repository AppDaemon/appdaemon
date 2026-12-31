import asyncio
import functools
import threading
from collections import defaultdict
from logging import Logger
from typing import TYPE_CHECKING, Any, Callable, Protocol

from .auth import AuthContext
from .authorization import ADMINISTRATOR, SERVICE_CALL, Access, AuthorizationDenied, Policy, authorize, authorize_runtime, capabilities
from .exceptions import DomainException, NamespaceException, ServiceException
from .runtime_activity import SERVICES
from .utils.functools import has_expanded_kwargs, unwrapped, warning_decorator
from .utils.threading import run_in_executor

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


class ServiceCallback(Protocol):
    """Simple :py:class:`~typing.Protocol` for callbacks for service results."""
    def __call__(self, result: Any) -> None:
        """Required form of the callback function for a service result."""


class Services:
    """Subsystem container for handling services

    Attributes:
        AD: Reference to the AppDaemon container object
        services: AppDaemon's internal service registry, which is a set of nested dicts, organized like this:

            * Namespace
            * Domain
            * Service name
            * Service Info
        services_lock: Re-entrant lock for preventing the service dict from being read and modified at the same time.
    """

    AD: "AppDaemon"
    name: str = "_services"
    logger: Logger
    error: Logger
    services: dict[
        str,                    # namespace
        dict[
            str,                # domain
            dict[
                str,            # service
                dict[str, Any]  # service info
            ]
        ]
    ]
    services_lock: threading.RLock
    app_registered_services: defaultdict[str, set[str]]  # TODO: remove this


    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.logger = ad.logging.get_child(self.name)
        self.error = ad.logging.get_error()
        self.services = {}
        self.services_lock = threading.RLock()
        self.app_registered_services = defaultdict(set)

    def register_service(
        self,
        namespace: str,
        domain: str,
        service: str,
        callback: Callable,
        silent: bool = False,
        name: str | None = None,
        objectid: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Register a service with AppDaemon. This method should only be used by AppDaemon internals.

        Services are tracked with a nested dicts structure.

        Args:
            namespace (str): Namespace of the service
            domain (str): Domain of the service
            service (str): Name of the service
            callback (Callable): Callback function to be called when the service is invoked
            silent (bool, optional): If True, do not send a registration event. Defaults to False (send the event).
            name (str | None, optional): Name of the app registering the service. Defaults to None.
            **kwargs: Additional keyword arguments to be passed to the callback function.
        """
        self.AD.require_runtime_work()
        self.logger.debug(
            "register_service called: %s.%s.%s -> %s",
            namespace,
            domain,
            service,
            callback,
        )

        with self.services_lock:
            if name is not None and objectid is not None:
                self.AD.app_management.capture_app_generation(name, objectid)
            # first we confirm if the namespace exists
            if name and not self.AD.state.namespace_exists(namespace):
                raise NamespaceException(f"Namespace {namespace}, doesn't exist")

            elif not callable(callback):
                raise ValueError(f"The given callback {callback} is not a callable function")

            if namespace not in self.services:
                self.services[namespace] = {}

            if domain not in self.services[namespace]:
                self.services[namespace][domain] = {}

            if service in self.services[namespace][domain]:
                # there was a service already registered before
                # so if a different app, we ask to deregister first
                service_app = self.services[namespace][domain][service].get("__name")
                service_objectid = self.services[namespace][domain][service].get("__objectid")
                if service_app == name and service_objectid != objectid:
                    raise RuntimeError(
                        f"Service '{namespace}:{domain}:{service}' is still owned by an older generation of '{name}'"
                    )
                if service_app and service_app != name:
                    self.logger.warning(
                        f"This service '{domain}/{service}' already registered to a "
                        f"different app '{service_app}', and so cannot be registered "
                        f"to {name}. Do deregister from app first"
                    )
                    return

            self.services[namespace][domain][service] = {
                "callback": callback,
                "__name": name,
                "__objectid": objectid,
                **kwargs
            }

            if name:
                self.app_registered_services[name].add(f"{namespace}:{domain}:{service}")

            if not silent:
                data = {
                    "event_type": "service_registered",
                    "data": {"namespace": namespace, "domain": domain, "service": service},
                }
                self.AD.create_task(self.AD.events.process_event(namespace, data), cleanup=self.AD.in_shutdown_cleanup)

    def get_service_owner(
        self,
        namespace: str,
        domain: str,
        service: str,
    ) -> tuple[str, str | None] | None:
        definition = self.services.get(namespace, {}).get(domain, {}).get(service)
        if not isinstance(definition, dict):
            return None
        owner_name = definition.get("__name")
        owner_id = definition.get("__objectid")
        if isinstance(owner_name, str):
            return owner_name, owner_id if isinstance(owner_id, str) else None
        return None

    def deregister_service(
        self,
        namespace: str,
        domain: str,
        service: str,
        name: str,
        objectid: str | None = None,
    ) -> bool:
        """Used to unregister a service"""

        self.logger.debug(
            "deregister_service called: %s:%s:%s %s",
            namespace,
            domain,
            service,
            name,
        )

        if name not in self.app_registered_services:
            raise ValueError(f"The given App {name} has no services registered")

        app_service = f"{namespace}:{domain}:{service}"

        if app_service not in self.app_registered_services[name]:
            raise ValueError(f"The given App {name} doesn't have the given service registered it")

        # if it gets here, then time to deregister
        with self.services_lock:
            definition = self.services.get(namespace, {}).get(domain, {}).get(service)
            if (
                definition is None
                or definition.get("__name") != name
                or (objectid is not None and definition.get("__objectid") != objectid)
            ):
                return False
            # it belongs to the app
            del self.services[namespace][domain][service]

            data = {
                "event_type": "service_deregistered",
                "data": {"namespace": namespace, "domain": domain, "service": service, "app": name},
            }
            self.AD.create_task(
                self.AD.events.process_event(namespace, data), cleanup=self.AD.in_shutdown_cleanup)

            # now check if that domain is empty
            # if it is, remove it also
            if self.services[namespace][domain] == {}:
                # its empty
                del self.services[namespace][domain]

            # now check if that namespace is empty
            # if it is, remove it also
            if self.services[namespace] == {}:
                # its empty
                del self.services[namespace]

            self.app_registered_services[name].remove(app_service)

            if not self.app_registered_services[name]:
                del self.app_registered_services[name]

            return True

    def clear_services(self, name: str, objectid: str | None = None) -> None:
        """Clear any services registered by the app with the given name."""
        with self.services_lock:
            for app_service in self.list_app_services(name):
                definition = self.services.get(app_service["namespace"], {}).get(
                    app_service["domain"], {}
                ).get(app_service["service"])
                if definition is not None and (
                    objectid is None or definition.get("__objectid") == objectid
                ):
                    self.deregister_service(
                        **app_service,
                        objectid=definition.get("__objectid"),
                    )

    def clear_plugin_services(self, plugin: object) -> None:
        """Remove only registrations bound to the retiring plugin instance."""
        with self.services_lock:
            for domains in self.services.values():
                for services in domains.values():
                    for service, definition in list(services.items()):
                        callback = definition.get("callback")
                        if definition.get("__name") is None and callable(callback) and self._plugin_callback(callback, plugin):
                            del services[service]

    def list_services(self, ns: str = "global") -> list[dict[str, str]]:
        with self.services_lock:
            return [
                {"namespace": namespace, "domain": domain, "service": service}
                for namespace, ns_services in self.services.items()
                if ns == "global" or ns == namespace
                for domain, domain_services in ns_services.items()
                for service in domain_services
            ]

    def list_app_services(self, app_name: str) -> list[dict[str, str]]:
        return [
            dict(
                namespace=namespace,
                domain=domain,
                service=service_name,
                name=app_name,
            )
            for namespace, ns_services in self.services.items()
            for domain, domain_services in ns_services.items()
            for service_name, info in domain_services.items()
            if info.get("__name") == app_name
        ]

    def set_external_service_policy(
        self,
        namespace: str,
        domain: str,
        service: str,
        policy: Policy,
        *,
        name: str | None = None,
        objectid: str | None = None,
    ) -> None:
        """Set the external policy for a registered service from trusted server code."""
        if not isinstance(policy, Policy):
            raise TypeError("Service authorization policy must be a Policy")
        with self.services_lock:
            definition = self.services[namespace][domain][service]
            if objectid is not None and (
                definition.get("__name") != name or definition.get("__objectid") != objectid
            ):
                raise RuntimeError("The service is no longer owned by this application generation")
            definition["__external_policy"] = policy

    @staticmethod
    def _external_policy(policy: Policy) -> Policy:
        if policy.access is Access.CAPABILITIES:
            return capabilities("service.call", *policy.capabilities)
        if policy.access is Access.ADMINISTRATOR:
            return ADMINISTRATOR
        return SERVICE_CALL

    @staticmethod
    def _plugin_callback(callback: Callable, plugin: object) -> bool:
        visited: set[int] = set()
        while id(callback) not in visited:
            visited.add(id(callback))
            if getattr(callback, "__self__", None) is plugin:
                return True
            wrapped = callback.func if isinstance(callback, functools.partial) else getattr(callback, "__wrapped__", None)
            if wrapped is None:
                return False
            callback = wrapped
        return False

    def list_external_services(self, context: AuthContext) -> list[dict[str, Any]]:
        """List services visible to a managed identity without invoking them."""
        administrator = authorize_runtime(self.AD.auth, context, ADMINISTRATOR)
        can_call = authorize_runtime(self.AD.auth, context, SERVICE_CALL)
        result = []
        with self.services_lock:
            for namespace, domains in self.services.items():
                for domain, services in domains.items():
                    for service, definition in services.items():
                        policy = self._external_policy(definition.get("__external_policy", ADMINISTRATOR))
                        allowed = can_call and authorize_runtime(self.AD.auth, context, policy)
                        if not administrator and not allowed:
                            continue
                        item = {"namespace": namespace, "domain": domain, "service": service, "can_call": allowed}
                        plugin = self.AD.plugins.get_plugin_object(namespace)
                        if plugin is not None and getattr(definition["callback"], "__self__", None) is plugin:
                            from appdaemon.plugins.hass.hassplugin import HassPlugin

                            if type(plugin) is HassPlugin and getattr(definition["callback"], "__func__", None) is HassPlugin.call_plugin_service:
                                metadata = plugin.services.get(domain, {}).get(service)
                                if isinstance(metadata, dict):
                                    item["metadata"] = metadata
                        result.append(item)
        return result

    async def call_service_external(
        self,
        context: AuthContext,
        namespace: str,
        domain: str,
        service: str,
        data: dict[str, Any] | None = None,
        *,
        source: str | None = None,
        report_outcome: bool = False,
    ) -> Any:
        """Authorize an external invocation against the exact registered service."""
        self.AD.require_runtime_work()
        with self.services_lock:
            definition = self.services.get(namespace, {}).get(domain, {}).get(service)
            policy = definition.get("__external_policy", ADMINISTRATOR) if definition is not None else ADMINISTRATOR
        required = self._external_policy(policy)
        await authorize(self.AD.auth, context, SERVICE_CALL, operation="service.invoke", source=source)
        await authorize(self.AD.auth, context, required, operation="service.invoke", source=source)
        if data is not None and "namespace" in data and data["namespace"] != namespace:
            await authorize(self.AD.auth, context, ADMINISTRATOR, operation="service.namespace_override", source=source)
        with self.services_lock:
            current = self.services.get(namespace, {}).get(domain, {}).get(service)
            if current is not definition or (current is not None and current.get("__external_policy", ADMINISTRATOR) != policy):
                raise AuthorizationDenied
            if not report_outcome:
                return await self.call_service(namespace, domain, service, data)
            plugin = self.AD.plugins.get_plugin_object(namespace)
            callback = definition["callback"]
            try:
                result = await self.call_service(namespace, domain, service, data, raise_errors=True)
            except (TimeoutError, ConnectionError) as error:
                self.logger.warning("Service callback outcome is unknown: %s", type(error).__name__)
                return {"outcome": "unknown", "result": None}
            except Exception as error:
                self.logger.warning("Service callback failed: %s", type(error).__name__)
                return {"outcome": "failed", "result": None}
            if plugin is not None and self._plugin_callback(callback, plugin):
                from appdaemon.plugins.hass.hassplugin import HassPlugin

                if (
                    type(plugin) is HassPlugin
                    and getattr(callback, "__self__", None) is plugin
                    and getattr(callback, "__func__", None) is HassPlugin.call_plugin_service
                    and (domain, service) not in {("database", "history"), ("render", "template")}
                    and isinstance(result, dict)
                    and result.get("ad_status") == "OK"
                    and isinstance(result.get("success"), bool)
                ):
                    return {"outcome": "success" if result["success"] else "rejected", "result": result}
                return {"outcome": "unknown", "result": result}
            return {"outcome": "success", "result": result}

    async def call_service(
        self,
        namespace: str,
        domain: str,
        service: str,
        data: dict[str, Any] | None = None,  # Don't expand with **data
        *,
        raise_errors: bool = False,
        app_owner: tuple[str, str] | None = None,
    ) -> Any:
        self.AD.require_runtime_work(cleanup=True)
        self.logger.debug(
            "call_service: namespace=%s domain=%s service=%s data=%s",
            namespace,
            domain,
            service,
            data,
        )

        # data can be None, later on we assume it is not!
        if data is None:
            data = {}

        with self.services_lock:
            if ns_services := self.services.get(namespace):
                if domain_services := ns_services.get(domain):
                    if service not in domain_services:
                        raise ServiceException(namespace, domain, service, list(domain_services.keys()))
                else:
                    raise DomainException(namespace, domain)
            else:
                raise NamespaceException(namespace)

            # If we have namespace in data it's an override for the domain of the eventual service call, as distinct
            # from the namespace the call itself is executed from. e.g. set_state() is in the AppDaemon namespace but
            # needs to operate on a different namespace, e.g. "default"

            # This means that data can't be expanded with **data

            ns = data.pop('namespace', namespace)

            service_def = self.services[namespace][domain][service]
            owner_name = service_def.get("__name")
            owner_id = service_def.get("__objectid")
            funcref = service_def["callback"]

            match isasync := service_def.pop("__async", 'auto'):
                case 'auto':
                    # Remove any wrappers from the funcref before determining if it's async or not
                    isasync = asyncio.iscoroutinefunction(unwrapped(funcref))
                case bool():
                    pass  # isasync already set as a bool from above
                case _:
                    raise TypeError(f'Invalid __async type: {isasync}')

            use_dictionary_unpacking = has_expanded_kwargs(funcref)
            funcref = functools.partial(funcref, ns, domain, service)

            async def invoke_service():
                if owner_id is not None and (
                    not isinstance(owner_name, str)
                    or self.AD.app_management.get_app_instance(owner_name, owner_id) is None
                ):
                    raise RuntimeError("The service owner application generation is no longer active")
                with self.services_lock:
                    if self.services.get(namespace, {}).get(domain, {}).get(service) is not service_def:
                        raise RuntimeError("The service registration changed before invocation")
                callback_kwargs = {"app_owner": app_owner} if service_def.get("app_owner_aware") else {}
                if isasync:
                    coro = funcref(**data, **callback_kwargs) if use_dictionary_unpacking else funcref(data, **callback_kwargs)
                elif use_dictionary_unpacking:
                    coro = run_in_executor(self, funcref, **data, **callback_kwargs)
                else:
                    coro = run_in_executor(self, funcref, data, **callback_kwargs)
                return await coro

            @warning_decorator(error_text=f"Unexpected error calling service {ns}/{domain}/{service}")
            async def safe_service(self: 'Services'):
                return await invoke_service()

            self.AD.activity.record(SERVICES)
            if raise_errors:
                return await invoke_service()
            return await safe_service(self)
