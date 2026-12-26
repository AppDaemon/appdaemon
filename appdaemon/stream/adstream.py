import asyncio
import threading
import uuid
from typing import Any, Awaitable, Callable, cast

from sqlalchemy.exc import SQLAlchemyError

import appdaemon.utils as utils
from appdaemon.authorization import (
    ADMINISTRATOR,
    AUTHENTICATED,
    EVENT_LISTEN,
    INTERACTIVE,
    LOGS_READ,
    PUBLIC,
    SERVICE_CALL,
    STATE_READ,
    AuthenticationRequired,
    AuthorizationDenied,
    authorize,
    is_administrative_event,
)
from appdaemon.appdaemon import AppDaemon
from appdaemon.exceptions import RequestHandlerException
from appdaemon.stream.socketio_handler import SocketIOHandler
from appdaemon.stream.sockjs_handler import SockJSHandler
from appdaemon.stream.ws_handler import WSHandler
from appdaemon.stream.auth_management import ManagementError, SELF_OPERATIONS, audit_denial, execute as execute_auth_management


STREAM_PROTOCOL_VERSION = 1

STREAM_POLICIES = {
    "hello": PUBLIC,
    "get_auth_context": AUTHENTICATED,
    "get_ui_contributions": AUTHENTICATED,
    "auth_manage": ADMINISTRATOR,
    "get_services": ADMINISTRATOR,
    "list_dashes": ADMINISTRATOR,
    "get_logs": LOGS_READ,
    "fire_event": ADMINISTRATOR,
    "call_service": SERVICE_CALL,
    "get_state": STATE_READ,
    "listen_state": STATE_READ,
    "listen_state_feed": STATE_READ,
    "cancel_state_feed": STATE_READ,
    "cancel_listen_state": AUTHENTICATED,
    "listen_event": EVENT_LISTEN,
    "cancel_listen_event": AUTHENTICATED,
}


class ADStream:
    name: str = "_adstream"

    def __init__(self, ad: AppDaemon, app, transport):
        self.AD = ad
        self.logger = ad.logging.get_child("_stream")
        self.access = ad.logging.get_access()
        self.app = app
        self.transport = transport
        self.handlers = {}
        self.handlers_lock = threading.RLock()

        if self.transport == "ws":
            self.stream_handler = WSHandler(self, app, "/stream", self.AD)
        elif self.transport == "socketio":
            self.stream_handler = SocketIOHandler(self, app, "/stream", self.AD)
        elif self.transport == "sockjs":
            self.stream_handler = SockJSHandler(self, app, "/stream", self.AD)
        else:
            self.logger.warning("Unknown stream type: %s", transport)

    def get_handler(self, id):
        with self.handlers_lock:
            for handle in self.handlers:
                if self.handlers[handle].stream.client_id == id:
                    return self.handlers[handle]
        return None

    def get_handle(self, id):
        with self.handlers_lock:
            for handle in self.handlers:
                if self.handlers[handle].stream.client_id == id:
                    return handle
        return None

    async def on_connect(self, request):
        # New connection - create a handler and add it to the list
        handle = uuid.uuid4().hex
        rh = self._create_handler(handle, request)
        with self.handlers_lock:
            self.handlers[handle] = rh
        try:
            return await rh.stream.run()
        except BaseException:
            await rh._on_disconnect()
            raise

    def _create_handler(self, handle, request):
        return RequestHandler(self.AD, self, handle, request)

    async def on_disconnect(self, handle):
        with self.handlers_lock:
            self.handlers.pop(handle, None)

    async def process_event(self, data, producer=None):  # noqa: C901
        try:
            with self.handlers_lock:
                if len(self.handlers) > 0:
                    # self.logger.debug("Sending data: %s", data)
                    for handler in self.handlers:
                        if self.handlers[handler].authed is True:  # if authenticated
                            # await self.handlers[handler]._event(data)
                            asyncio.ensure_future(self.handlers[handler]._event(data, producer))

        except Exception as error:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error during 'process_event()': %s", type(error).__name__)
            self.logger.error("-" * 60)


## Any method here that doesn't begin with "_" will be exposed to the stream
## directly. Only Create public methods here if you wish to make them
## stream commands.
class RequestHandler:
    name: str = "_request_handler"

    def __init__(self, ad: AppDaemon, adstream, handle, request):
        self.AD = ad
        self.handle = handle
        self.adstream = adstream
        self.auth_context = self.AD.auth.legacy_anonymous_context()
        self.authed = self.auth_context is not None
        self.client_name = None
        self._disconnected = False
        if isinstance(request, dict):
            self.source = request.get("environ", {}).get("REMOTE_ADDR")
        else:
            self.source = getattr(request, "remote", None)
        self.subscriptions = {
            "state": {},
            "event": {},
        }

        self.logger = ad.logging.get_child("_stream")
        self.access = ad.logging.get_access()

        # Create a stream
        #
        self.stream = self.adstream.stream_handler.makeStream(self.AD, request, on_message=self._on_message, on_disconnect=self._on_disconnect)
        #

    async def _on_message(self, data):
        await self._request(data)

    async def _on_disconnect(self):
        if self._disconnected:
            return
        self._disconnected = True
        self.subscriptions["state"].clear()
        self.subscriptions["event"].clear()
        await self.adstream.on_disconnect(self.handle)
        self.access.info("Stream client disconnected")
        event_data = {
            "event_type": "stream_disconnected",
            "data": {"client_name": self.client_name},
        }

        await self.AD.events.process_event("admin", event_data)

    def _event_policy(self, data, producer):
        event_type = data["event_type"]
        if event_type == "state_changed":
            return STATE_READ
        if event_type == "__AD_LOG_EVENT":
            return LOGS_READ
        if is_administrative_event(data["namespace"], event_type):
            return ADMINISTRATOR
        if self.AD.events.is_classified_producer(producer, data["namespace"], event_type) is True:
            return EVENT_LISTEN
        return ADMINISTRATOR

    async def _event(self, data, producer=None):
        if self.auth_context is not None and not self.auth_context.method.startswith("legacy."):
            policy = self._event_policy(data, producer)
            try:
                await authorize(self.AD.auth, self.auth_context, policy, operation="stream.event", audit=False)
            except (AuthenticationRequired, AuthorizationDenied):
                return
            except SQLAlchemyError as error:
                self.logger.error("Stream event authorization failed: %s", type(error).__name__)
                return
        # Sends yield to cancellation, disconnect, and registration of reused handles.
        if data["event_type"] == "state_changed":
            for handle, sub in list(self.subscriptions["state"].items()):
                if self.subscriptions["state"].get(handle) is not sub:
                    continue
                if sub["namespace"].endswith("*"):
                    if not data["namespace"].startswith(sub["namespace"][:-1]):
                        continue
                else:
                    if not data["namespace"] == sub["namespace"]:
                        continue

                if sub["entity_id"].endswith("*"):
                    if not data["data"]["entity_id"].startswith(sub["entity_id"][:-1]):
                        continue
                else:
                    if not data["data"]["entity_id"] == sub["entity_id"]:
                        continue

                await self._respond_subscription(
                    {"data": data, "response_id": sub["response_id"], "response_type": "state_changed"},
                    "state",
                    handle,
                    sub,
                )
            return

        for handle, sub in list(self.subscriptions["event"].items()):
            if self.subscriptions["event"].get(handle) is not sub:
                continue
            if sub["namespace"].endswith("*"):
                if not data["namespace"].startswith(sub["namespace"][:-1]):
                    continue
            else:
                if not data["namespace"] == sub["namespace"]:
                    continue

            if sub["event"].endswith("*"):
                if not data["event_type"].startswith(sub["event"][:-1]):
                    continue
            else:
                if not data["event_type"] == sub["event"]:
                    continue

            await self._respond_subscription(
                {"data": data, "response_id": sub["response_id"], "response_type": "event"},
                "event",
                handle,
                sub,
            )

    async def _respond_subscription(self, data, kind, handle, subscription):
        await self._respond(data)

    async def _respond(self, data):
        self.logger.debug("Sending Stream response")
        await self.stream.sendclient(data)

    @staticmethod
    def _response_request(msg):
        if msg.get("request_type") not in ("hello", "get_auth_context", "auth_manage"):
            return msg
        return {key: msg[key] for key in ("request_type", "request_id") if key in msg}

    async def _response_success(self, msg, data=None):
        response = {"response_type": msg["request_type"]}
        if "request_id" in msg:
            response["response_id"] = msg["request_id"]
        response["response_success"] = True
        if data is None:
            response["data"] = {}
        else:
            response["data"] = data

        response["request"] = self._response_request(msg)

        await self._respond(response)

    async def _response_error(self, msg, error, *, error_code=None):
        response = {"response_type": msg.get("request_type")}
        if "request_id" in msg:
            response["response_id"] = msg["request_id"]
        response["response_success"] = False
        response["response_error"] = error
        if error_code is not None:
            response["error_code"] = error_code
            response["request"] = {key: msg[key] for key in ("request_type", "request_id") if key in msg}
        else:
            response["request"] = self._response_request(msg)

        await self._respond(response)

    async def _request(self, msg):
        self.logger.debug("Received Stream request")

        if not isinstance(msg, dict):
            return
        if not isinstance(msg.get("request_type"), str) or not msg["request_type"]:
            return await self._response_error(msg, "invalid request")

        if msg["request_type"][0] == "_":
            return await self._response_error(msg, "forbidden request")

        if not hasattr(self, msg["request_type"]):
            return await self._response_error(msg, "unavailable request")

        fn: Any = getattr(self, msg["request_type"])

        if not callable(fn):
            return await self._response_error(msg, "uncallable request")

        request_data = msg.get("data", {})
        request_id = msg.get("request_id", None)

        try:
            if not self.authed and msg["request_type"] != "hello":
                if msg["request_type"] == "auth_manage":
                    raise AuthenticationRequired
                raise RequestHandlerException("unauthorized")
            policy = self._request_policy(msg["request_type"], request_data)
            await authorize(
                self.AD.auth,
                self.auth_context,
                policy,
                operation=f"stream.{msg['request_type']}",
                source=self.source,
                audit=msg["request_type"] != "auth_manage",
                legacy_allowed=msg["request_type"] in STREAM_POLICIES and msg["request_type"] != "auth_manage",
            )
            handler = cast(Callable[[Any, Any], Awaitable[Any]], fn)
            data = await handler(request_data, request_id)
            if data is not None or request_id is not None:
                return await self._response_success(msg, data)
        except AuthenticationRequired:
            if msg["request_type"] == "auth_manage":
                await audit_denial(self.AD.auth, self.auth_context, request_data, self.source, "unauthorized")
            return await self._response_error(msg, "unauthorized", error_code="unauthorized")
        except AuthorizationDenied:
            if msg["request_type"] == "auth_manage":
                await audit_denial(self.AD.auth, self.auth_context, request_data, self.source, "forbidden")
            return await self._response_error(msg, "forbidden", error_code="forbidden")
        except ManagementError as error:
            return await self._response_error(msg, str(error), error_code=error.code)
        except SQLAlchemyError as error:
            self.logger.error("Stream authorization failed: %s", type(error).__name__)
            if msg["request_type"] == "auth_manage":
                await audit_denial(self.AD.auth, self.auth_context, request_data, self.source, "unavailable")
            return await self._response_error(msg, "Authorization unavailable", error_code="unavailable")
        except RequestHandlerException as e:
            return await self._response_error(msg, str(e))
        except Exception as e:
            if msg["request_type"] == "hello":
                self.logger.error("Unexpected stream authentication error: %s", type(e).__name__)
                return await self._response_error(msg, "Unknown authentication error")
            if msg["request_type"] == "auth_manage":
                self.logger.error("Unexpected authentication management error: %s", type(e).__name__)
                await audit_denial(self.AD.auth, self.auth_context, request_data, self.source, "internal_error")
                return await self._response_error(msg, "Authentication management failed", error_code="internal_error")
            await self._response_error(msg, "Unknown error occurred, check AppDaemon logs: {}".format(str(e)))
            raise

    @staticmethod
    def _request_policy(request_type, request_data):
        if request_type == "auth_manage" and isinstance(request_data, dict):
            operation = request_data.get("operation")
            if isinstance(operation, str) and operation in SELF_OPERATIONS:
                return INTERACTIVE
        if request_type == "listen_event" and isinstance(request_data, dict) and request_data.get("event") == "__AD_LOG_EVENT":
            return LOGS_READ
        return STREAM_POLICIES.get(request_type, ADMINISTRATOR)

    async def auth_manage(self, data, request_id):
        return await execute_auth_management(self.AD.auth, self.auth_context, data, source=self.source)

    async def hello(self, data, request_id):
        if not isinstance(data, dict):
            raise RequestHandlerException("invalid hello data")
        if "client_name" not in data:
            raise RequestHandlerException("client_name required")
        else:
            self.client_name = data["client_name"]

        if not self.authed or self.auth_context is None or self.auth_context.principal == "legacy.anonymous":
            needs_limit = self.AD.auth.legacy_requires_password
            if needs_limit and not self.AD.auth.rate_limiter.admit(self.source or "<unknown>"):
                await self.AD.auth.audit_stream_authentication(None, method="legacy.stream", source=self.source, failure_category="rate_limited")
                raise RequestHandlerException("authorization failed")
            try:
                self.auth_context = await self.AD.auth.authenticate_legacy_stream(
                    password=data.get("password"),
                    cookie=data.get("cookie"),
                    source=self.source,
                )
            finally:
                if needs_limit:
                    self.AD.auth.rate_limiter.release()
            self.authed = self.auth_context is not None

        if not self.authed:
            raise RequestHandlerException("authorization failed")

        self.stream.set_client_name(self.client_name)

        self.access.info("New Stream client connected")
        response_data = {"version": utils.__version__, "stream_version": STREAM_PROTOCOL_VERSION, "features": ["ui_contributions"]}

        event_data = {
            "event_type": "stream_connected",
            "data": {"client_name": self.client_name},
        }

        await self.AD.events.process_event("admin", event_data)

        return response_data

    async def get_auth_context(self, data, request_id):
        if not self.authed or self.auth_context is None:
            raise RequestHandlerException("unauthorized")
        context = self.auth_context
        if context.current_validator is not None:
            context = await context.current_validator()
        if context is None:
            raise RequestHandlerException("unauthorized")
        identity = await self.AD.auth.describe_identity(context)
        if identity is None:
            raise RequestHandlerException("unauthorized")
        return identity

    async def get_ui_contributions(self, data, request_id):
        context = self.auth_context
        if context is None or context.principal == "legacy.anonymous":
            raise AuthenticationRequired
        if context.current_validator is not None:
            context = await context.current_validator()
        if context is None:
            raise AuthenticationRequired
        return {"navigation": self.AD.extensions.ui_navigation(context.effective_capabilities)}

    async def get_services(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        return self.AD.services.list_services()

    async def list_dashes(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if self.AD.http is not None and self.AD.http.dashboard_obj is not None:
            dashes = await utils.run_in_executor(self, self.AD.http.dashboard_obj.list_dashes)
        else:
            dashes = None

        return dashes

    async def get_logs(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")
        if "maxlines" in data:
            ml = data["maxlines"]
        else:
            ml = 100

        return await self.AD.logging.get_admin_logs(ml)

    async def fire_event(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if "namespace" not in data:
            raise RequestHandlerException("invalid namespace")

        if "event" not in data:
            raise RequestHandlerException("invalid event")

        event_data = data.get("data", {})

        return await self.AD.events.fire_event(data["namespace"], data["event"], **event_data)

    async def call_service(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if "namespace" not in data:
            raise RequestHandlerException("invalid namespace")

        if "service" not in data:
            raise RequestHandlerException("invalid service")
        else:
            service = data["service"]

        if "domain" not in data:
            d, s = service.split("/")
            if d and s:
                domain = d
                service = s
            else:
                raise RequestHandlerException("invalid domain")
        else:
            domain = data["domain"]

        if "data" not in data:
            service_data = {}
        else:
            if "service" in data["data"]:
                del data["data"]["service"]

            service_data = data["data"]

            if "__name" in service_data:
                del service_data["__name"]

        if self.auth_context is not None and not self.auth_context.method.startswith("legacy."):
            return await self.AD.services.call_service_external(self.auth_context, data["namespace"], domain, service, service_data, source=self.source)
        return await self.AD.services.call_service(namespace=data["namespace"], domain=domain, service=service, data=service_data)

    async def get_state(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        namespace = data.get("namespace", None)
        entity_id = data.get("entity_id", None)

        if entity_id is not None and namespace is None:
            raise RequestHandlerException("entity_id cannot be set without namespace")

        return self.AD.state.get_entity(namespace, entity_id, self.client_name)

    async def listen_state(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if "namespace" not in data:
            raise RequestHandlerException("invalid namespace")

        if "entity_id" not in data:
            raise RequestHandlerException("invalid entity_id")

        handle = data.get("handle", uuid.uuid4().hex)

        if handle in self.subscriptions["state"]:
            raise RequestHandlerException("handle already exists")

        self.subscriptions["state"][handle] = {
            "response_id": request_id,
            "namespace": data["namespace"],
            "entity_id": data["entity_id"],
        }

        return handle

    async def cancel_listen_state(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if "handle" not in data:
            raise RequestHandlerException("invalid handle")

        if data["handle"] not in self.subscriptions["state"]:
            raise RequestHandlerException("invalid handle")

        del self.subscriptions["state"][data["handle"]]

        return True

    async def listen_event(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if "namespace" not in data:
            raise RequestHandlerException("invalid namespace")

        if "event" not in data:
            raise RequestHandlerException("invalid event")

        handle = data.get("handle", uuid.uuid4().hex)

        if handle in self.subscriptions["event"]:
            raise RequestHandlerException("handle already exists")

        self.subscriptions["event"][handle] = {
            "response_id": request_id,
            "namespace": data["namespace"],
            "event": data["event"],
        }

        return handle

    async def cancel_listen_event(self, data, request_id):
        if not self.authed:
            raise RequestHandlerException("unauthorized")

        if "handle" not in data:
            raise RequestHandlerException("invalid handle")

        if data["handle"] not in self.subscriptions["event"]:
            raise RequestHandlerException("invalid handle")

        del self.subscriptions["event"][data["handle"]]

        return True
