from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse

import aiohttp


class StreamClientError(Exception):
    """Base exception for Stream client failures."""


class ConnectionError(StreamClientError):
    """The Stream connection failed or was closed."""


class AuthenticationError(StreamClientError):
    """The server rejected the client's credentials."""


class PermissionDeniedError(StreamClientError):
    """The authenticated client is not permitted to perform an operation."""


class ProtocolError(StreamClientError):
    """The server sent an invalid or unsupported Stream response."""


class InvalidArgumentError(StreamClientError, ValueError):
    """A Stream client argument is invalid."""


class TimeoutError(StreamClientError):
    """A Stream connection or request timed out."""


class RemoteOperationError(StreamClientError):
    """A stream operation was rejected with a structured server error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class UnsupportedOperationError(RemoteOperationError):
    """The server does not implement the requested operation."""

    def __init__(self, request_type: str):
        if request_type == "get_auth_context":
            message = "Server does not support identity discovery; upgrade AppDaemon to use 'auth whoami'."
        else:
            message = f"Server does not support '{request_type}'; check server version and configuration."
        super().__init__("unsupported_operation", message)


def validate_server_url(value: str) -> str:
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        raise InvalidArgumentError("Server URL must be a non-empty URL")
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError as error:
        raise InvalidArgumentError("Server URL is malformed") from error
    if parsed.scheme not in {"http", "https", "ws", "wss"}:
        raise InvalidArgumentError("Server URL must use http, https, ws, or wss")
    if not parsed.hostname:
        raise InvalidArgumentError("Server URL must include a host")
    if port is not None and not 1 <= port <= 65535:
        raise InvalidArgumentError("Server URL port must be between 1 and 65535")
    if parsed.username is not None or parsed.password is not None:
        raise InvalidArgumentError("Credentials must not be included in the server URL")
    if parsed.query:
        raise InvalidArgumentError("Query strings are not supported in server URLs")
    if parsed.fragment:
        raise InvalidArgumentError("Fragments are not supported in server URLs")
    path = parsed.path + ";" + parsed.params if parsed.params else parsed.path
    while True:
        decoded = unquote(path)
        if ";" in decoded:
            raise InvalidArgumentError("Path parameters are not supported in server URLs")
        if decoded == path:
            break
        path = decoded
    return value


def build_stream_url(server_url: str) -> str:
    validate_server_url(server_url)
    parsed = urlparse(server_url)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}[parsed.scheme]
    path = parsed.path.rstrip("/")
    if not path:
        path = "/stream"
    elif not path.endswith("/stream"):
        path = f"{path}/stream"
    return parsed._replace(scheme=scheme, path=path).geturl()


STREAM_PROTOCOL_VERSION = 1
SUPPORTED_STREAM_PROTOCOL_VERSIONS = {STREAM_PROTOCOL_VERSION}
UNSOLICITED_QUEUE_SIZE = 128
UNSOLICITED_TYPES = {"event", "state_changed"}
TRANSPORT_CLOSE_TIMEOUT = 1.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamResponse:
    request_id: str
    data: Any


class StreamClient:
    """Asynchronous client for AppDaemon's JSON WebSocket Stream API."""

    def __init__(
        self,
        url: str,
        *,
        password: str | None = None,
        cookie: str | None = None,
        token: str | None = None,
        session_cookie: str | None = None,
        timeout: float = 10,
        client_name: str = "appdaemon-stream-client",
    ) -> None:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise InvalidArgumentError("Timeout must be a finite number greater than zero")
        if not isinstance(client_name, str) or not client_name.strip():
            raise InvalidArgumentError("Client name must be a non-empty string")
        if token is not None and (not isinstance(token, str) or not token or len(token) > 4096):
            raise InvalidArgumentError("Token must be a non-empty string")
        if token is not None and (password is not None or cookie is not None):
            raise InvalidArgumentError("A managed token cannot be combined with legacy credentials")
        if session_cookie is not None:
            if not isinstance(session_cookie, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", session_cookie) is None:
                raise InvalidArgumentError("Invalid managed session cookie")
            if token is not None or password is not None or cookie is not None:
                raise InvalidArgumentError("A managed session cannot be combined with other credentials")
        self.url = build_stream_url(url)
        self.password = password
        self.cookie = cookie
        self.token = token
        self._session_cookie = session_cookie
        self.timeout = float(timeout)
        self.client_name = client_name
        self.session: aiohttp.ClientSession | None = None
        self.socket: aiohttp.ClientWebSocketResponse | None = None
        self.server_version: str | None = None
        self.stream_version: int | None = None
        self.features: frozenset[str] = frozenset()
        self.auth_context: dict[str, Any] | None = None
        self.dropped_events = 0

        self._pending: dict[str, tuple[str, asyncio.Future[Any]]] = {}
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=UNSOLICITED_QUEUE_SIZE)
        self._reader_task: asyncio.Task[None] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._reader_error: StreamClientError | None = None
        self._connected = False
        self._closing = True
        self._closed_event = asyncio.Event()
        self._closed_event.set()
        self._send_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._transport_lock = asyncio.Lock()

    async def __aenter__(self) -> StreamClient:
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def connect(self) -> None:
        if self.session is not None or self.socket is not None:
            raise ConnectionError("Stream client is already initialized")

        self._closing = False
        self._closed_event.clear()
        self._reader_error = None
        try:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout))
            headers = None
            if self._session_cookie is not None:
                parsed = urlparse(self.url)
                origin = parsed._replace(scheme={"ws": "http", "wss": "https"}[parsed.scheme], path="", params="", query="", fragment="").geturl()
                headers = {"Origin": origin, "Cookie": f"ad_session={self._session_cookie}"}
            self.socket = await self.session.ws_connect(
                self.url,
                heartbeat=None,
                headers=headers,
            )
        except asyncio.TimeoutError as error:
            await self.close()
            raise TimeoutError("Timed out connecting to the AppDaemon Stream API") from error
        except aiohttp.ClientError as error:
            await self.close()
            raise ConnectionError("Unable to connect to the AppDaemon Stream API") from error
        except asyncio.CancelledError:
            await self.close()
            raise
        except BaseException:
            await self.close()
            raise

        if self._closing:
            await self.close()
            raise ConnectionError("AppDaemon Stream connection is closed")

        self._reader_task = asyncio.create_task(self._read_messages(), name="appdaemon-stream-reader")
        hello_data: dict[str, Any] = {"client_name": self.client_name, "features": ["config_management_v1"]}
        if self.token is not None:
            hello_data["token"] = self.token
        elif self.password is not None:
            hello_data["password"] = self.password
        elif self.cookie is not None:
            hello_data["cookie"] = self.cookie

        handshake_complete = False
        try:
            hello = await self.request("hello", hello_data, timeout=self.timeout)
            self._validate_handshake(hello)
            if self._closing:
                raise self._reader_error or ConnectionError("AppDaemon Stream connection is closed")
            self._connected = True
            handshake_complete = True
        finally:
            if not handshake_complete:
                await self.close()

    def _validate_handshake(self, data: Any) -> None:
        if not isinstance(data, dict):
            raise ProtocolError("Malformed AppDaemon hello response")
        version = data.get("version")
        if not isinstance(version, str) or not version:
            raise ProtocolError("AppDaemon hello response has no valid server version")
        stream_version = data.get("stream_version", STREAM_PROTOCOL_VERSION)
        if type(stream_version) is not int or stream_version <= 0:
            raise ProtocolError("AppDaemon hello response has an invalid Stream protocol version")
        if stream_version not in SUPPORTED_STREAM_PROTOCOL_VERSIONS:
            raise ProtocolError(f"Unsupported AppDaemon Stream protocol version: {stream_version}")
        features = data.get("features", [])
        if not isinstance(features, list) or not all(isinstance(feature, str) for feature in features):
            raise ProtocolError("AppDaemon hello response has invalid features")
        context = self._parse_auth_context(data["auth"]) if "auth" in data else None
        if self.token is not None and (context is None or context.get("auth_method") != "access_token"):
            raise AuthenticationError("Server did not confirm managed token authentication")
        self.server_version = version
        self.stream_version = stream_version
        self.features = frozenset(features)
        self.auth_context = context

    @staticmethod
    def _parse_auth_context(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ProtocolError("Malformed authentication metadata")
        result: dict[str, Any] = {}
        for key in ("principal", "user_id", "username", "display_name", "auth_method"):
            item = value.get(key)
            if item is not None and not isinstance(item, str):
                raise ProtocolError("Malformed authentication metadata")
            if key in value:
                result[key] = item
        if "is_administrator" in value:
            if not isinstance(value["is_administrator"], bool):
                raise ProtocolError("Malformed authentication metadata")
            result["is_administrator"] = value["is_administrator"]
        if value.get("auth_method") == "access_token" and value.get("is_administrator") is True:
            raise ProtocolError("Invalid administrator token metadata")
        if "capabilities" in value:
            capabilities = value["capabilities"]
            if not isinstance(capabilities, list) or not all(isinstance(item, str) for item in capabilities):
                raise ProtocolError("Malformed authentication metadata")
            result["capabilities"] = list(capabilities)
        return result

    def has_capability(self, capability: str) -> bool | None:
        """Return advisory capability status, or None when metadata is unavailable."""
        if self.auth_context is None or "capabilities" not in self.auth_context:
            return None
        return bool(self.auth_context.get("is_administrator")) or capability in self.auth_context["capabilities"]

    async def get_auth_context(self) -> dict[str, Any]:
        """Fetch current advisory identity and capabilities from the server."""
        context = self._parse_auth_context(await self.request("get_auth_context"))
        if self._closing or not self._connected:
            raise self._reader_error or ConnectionError("AppDaemon Stream connection is closed")
        self.auth_context = context
        return context

    async def config_manage(
        self,
        action: str,
        *,
        expected_revision: str | None = None,
        edits: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Perform a configuration management operation on a capable server."""
        data: dict[str, Any] = {"action": action}
        if expected_revision is not None:
            data["expected_revision"] = expected_revision
        if edits is not None:
            data["edits"] = edits
        return await self.request("config_manage", data)

    async def close(self) -> None:
        self._closing = True
        self._connected = False
        self.auth_context = None
        self.features = frozenset()
        self._closed_event.set()
        self._fail_pending(ConnectionError("AppDaemon Stream connection is closed"))
        async with self._close_lock:
            reader = self._reader_task
            if reader is not None and reader is not asyncio.current_task() and not reader.done():
                reader.cancel()
            try:
                await asyncio.shield(self._start_transport_cleanup())
            finally:
                if reader is not None and reader is not asyncio.current_task():
                    await asyncio.gather(reader, return_exceptions=True)
                if self._reader_task is reader:
                    self._reader_task = None

    def _start_transport_cleanup(self) -> asyncio.Task[None]:
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._close_transport())
            self._cleanup_task.add_done_callback(self._report_cleanup_failure)
        return self._cleanup_task

    @staticmethod
    def _report_cleanup_failure(task: asyncio.Task[Any]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Stream transport cleanup failed: %s", type(error).__name__)

    async def _bounded_transport_close(self, awaitable, component: str) -> None:
        task = asyncio.create_task(awaitable)
        try:
            done, _ = await asyncio.wait({task}, timeout=TRANSPORT_CLOSE_TIMEOUT)
            if task in done:
                task.result()
            else:
                task.cancel()
                task.add_done_callback(self._report_cleanup_failure)
                logger.warning("Timed out closing the Stream %s", component)
        except asyncio.CancelledError:
            task.cancel()
            task.add_done_callback(self._report_cleanup_failure)
            raise

    async def _close_transport(self) -> None:
        async with self._transport_lock:
            socket, session = self.socket, self.session
            try:
                if socket is not None and not socket.closed:
                    await self._bounded_transport_close(socket.close(), "WebSocket")
            finally:
                if session is not None and not session.closed:
                    await self._bounded_transport_close(session.close(), "session")
                if session is None or session.closed:
                    self.session = None
                if socket is None or socket.closed or (isinstance(socket, aiohttp.ClientWebSocketResponse) and session is not None and session.closed):
                    self.socket = None

    def _fail_pending(self, error: StreamClientError) -> None:
        pending, self._pending = self._pending, {}
        for _, future in pending.values():
            if not future.done():
                future.set_exception(error)

    async def _read_messages(self) -> None:
        failure: StreamClientError | None = None
        try:
            while not self._closing:
                socket = self.socket
                if socket is None:
                    raise ConnectionError("AppDaemon Stream connection closed")
                message = await socket.receive()
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        decoded = json.loads(message.data)
                    except (TypeError, ValueError) as error:
                        raise ProtocolError("AppDaemon sent malformed JSON") from error
                    self._dispatch_message(decoded)
                elif message.type in {
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.ERROR,
                }:
                    raise ConnectionError("AppDaemon disconnected unexpectedly")
                elif message.type == aiohttp.WSMsgType.BINARY:
                    raise ProtocolError("AppDaemon sent a non-text Stream message")
        except asyncio.CancelledError:
            raise
        except StreamClientError as error:
            failure = error
        except (aiohttp.ClientError, OSError) as error:
            failure = ConnectionError("AppDaemon Stream connection failed")
            failure.__cause__ = error
        except Exception as error:
            failure = ProtocolError("Unexpected failure while reading the AppDaemon Stream")
            failure.__cause__ = error
        finally:
            if not self._closing:
                self._reader_error = failure or ConnectionError("AppDaemon Stream connection closed")
                self._connected = False
                self.auth_context = None
                self.features = frozenset()
                self._closing = True
                self._closed_event.set()
                self._fail_pending(self._reader_error)
                await asyncio.shield(self._start_transport_cleanup())

    def _dispatch_message(self, message: Any) -> None:
        if not isinstance(message, dict):
            raise ProtocolError("AppDaemon sent a non-object Stream message")

        response_type = message.get("response_type")
        if response_type in UNSOLICITED_TYPES:
            if "data" not in message or not isinstance(message["data"], dict):
                raise ProtocolError("AppDaemon sent a malformed unsolicited Stream message")
            response_id = message.get("response_id")
            if response_id is not None and not isinstance(response_id, str):
                raise ProtocolError("AppDaemon sent an invalid unsolicited response identifier")
            if self._events.full():
                self._events.get_nowait()
                self.dropped_events += 1
            self._events.put_nowait(message)
            return

        response_id = message.get("response_id")
        if not isinstance(response_type, str) or not isinstance(response_id, str):
            raise ProtocolError("AppDaemon sent an incomplete Stream response")
        success = message.get("response_success")
        if not isinstance(success, bool):
            raise ProtocolError("AppDaemon sent a response without a success indicator")
        if success and "data" not in message:
            raise ProtocolError("AppDaemon sent a successful response without data")
        if not success and not isinstance(message.get("response_error"), str):
            raise ProtocolError("AppDaemon sent an unsuccessful response without an error")

        pending = self._pending.pop(response_id, None)
        if pending is None:
            return
        request_type, future = pending
        if response_type != request_type:
            if not future.done():
                future.set_exception(ProtocolError("AppDaemon returned an unexpected response type"))
            return
        if not future.done():
            if success:
                future.set_result(message["data"])
            else:
                error = message["response_error"].lower()
                code = message.get("error_code")
                if code is not None and not isinstance(code, str):
                    future.set_exception(ProtocolError("AppDaemon sent an invalid error code"))
                elif code == "forbidden":
                    future.set_exception(PermissionDeniedError("AppDaemon permission denied"))
                elif code == "unauthorized" or (
                    code is None and error in {"authorization failed", "unauthorized", "error handling http request: authorization failed", "error handling http request: unauthorized"}
                ):
                    future.set_exception(AuthenticationError("AppDaemon authentication failed"))
                elif code == "unsupported_operation" or (code is None and error == "unavailable request"):
                    future.set_exception(UnsupportedOperationError(request_type))
                elif code in {"invalid_argument", "not_found", "conflict", "protected_resource", "rate_limited", "unavailable", "internal_error"}:
                    future.set_exception(RemoteOperationError(code, message["response_error"]))
                elif code is None and error == "invalid request":
                    future.set_exception(RemoteOperationError("invalid_argument", "AppDaemon rejected the request as invalid"))
                else:
                    future.set_exception(RemoteOperationError("remote_error", f"AppDaemon rejected request '{request_type}'"))

    async def request(
        self,
        request_type: str,
        data: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return (await self.request_with_id(request_type, data, timeout=timeout)).data

    async def request_with_id(
        self,
        request_type: str,
        data: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> StreamResponse:
        """Return response data with its request ID for correlating notifications."""
        if not isinstance(request_type, str) or not request_type or request_type.startswith("_"):
            raise InvalidArgumentError("Request type must be a non-private command name")
        if self.socket is None or self.socket.closed or self._closing:
            raise ConnectionError("Not connected to AppDaemon")
        if self._reader_error is not None:
            raise self._reader_error
        if not self._connected and request_type != "hello":
            raise ConnectionError("AppDaemon Stream handshake is incomplete")
        if request_type == "config_manage" and "config_management_v1" not in self.features:
            raise UnsupportedOperationError(request_type)
        if data is not None and not isinstance(data, dict):
            raise InvalidArgumentError("Request data must be an object")
        request_timeout = self.timeout if timeout is None else timeout
        if not isinstance(request_timeout, (int, float)) or not math.isfinite(request_timeout) or request_timeout <= 0:
            raise InvalidArgumentError("Request timeout must be a finite number greater than zero")

        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = (request_type, future)
        message = {"request_type": request_type, "request_id": request_id, "data": data or {}}

        async def send_and_receive() -> Any:
            async with self._send_lock:
                if self._closing:
                    raise ConnectionError("AppDaemon Stream connection is closed")
                if self._reader_error is not None:
                    raise self._reader_error
                socket = self.socket
                if socket is None or socket.closed:
                    raise ConnectionError("Not connected to AppDaemon")
                await socket.send_json(message)
            return await future

        operation = asyncio.create_task(send_and_receive())
        closed = asyncio.create_task(self._closed_event.wait())
        try:
            async with asyncio.timeout(request_timeout):
                done, _ = await asyncio.wait({operation, closed}, return_when=asyncio.FIRST_COMPLETED)
                if operation in done:
                    return StreamResponse(request_id, operation.result())
                raise self._reader_error or ConnectionError("AppDaemon Stream connection is closed")
        except asyncio.TimeoutError as error:
            raise TimeoutError(f"Request '{request_type}' timed out") from error
        except (TypeError, ValueError) as error:
            if isinstance(error, StreamClientError):
                raise
            raise InvalidArgumentError("Request data must contain only JSON-compatible values") from error
        except (aiohttp.ClientError, OSError, RuntimeError) as error:
            connection_error = ConnectionError("Failed to send a request to AppDaemon")
            self._fail_pending(connection_error)
            await self.close()
            raise connection_error from error
        finally:
            self._remove_pending(request_id, future)
            for task in (operation, closed):
                if not task.done():
                    task.cancel()
            _, pending = await asyncio.wait({operation, closed}, timeout=TRANSPORT_CLOSE_TIMEOUT)
            for task in pending:
                task.add_done_callback(self._report_cleanup_failure)
            if pending:
                logger.warning("Stream request cancellation did not complete; closing its transport")
                await self.close()
            for task in (operation, closed):
                if task.done() and not task.cancelled():
                    task.exception()

    def _remove_pending(self, request_id: str, future: asyncio.Future[Any]) -> None:
        current = self._pending.get(request_id)
        if current is not None and current[1] is future:
            self._pending.pop(request_id, None)
        if not future.done():
            future.cancel()
        elif not future.cancelled():
            future.exception()

    async def next_event(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Drain queued events after closure, then raise the connection's closing error."""
        event_timeout = self.timeout if timeout is None else timeout
        if not isinstance(event_timeout, (int, float)) or not math.isfinite(event_timeout) or event_timeout <= 0:
            raise InvalidArgumentError("Event timeout must be a finite number greater than zero")
        if not self._events.empty():
            return self._events.get_nowait()
        if self._closed_event.is_set():
            raise self._reader_error or ConnectionError("AppDaemon Stream connection is closed")
        event_task = asyncio.create_task(self._events.get())
        closed = asyncio.create_task(self._closed_event.wait())
        try:
            done, _ = await asyncio.wait(
                {event_task, closed},
                timeout=event_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if event_task in done:
                return event_task.result()
            if closed in done:
                if not self._events.empty():
                    return self._events.get_nowait()
                raise self._reader_error or ConnectionError("AppDaemon Stream connection closed")
            raise TimeoutError("Timed out waiting for an AppDaemon Stream event")
        finally:
            for task in (event_task, closed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(event_task, closed, return_exceptions=True)
