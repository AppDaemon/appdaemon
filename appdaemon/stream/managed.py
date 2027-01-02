"""Managed stream authentication and connection lifecycle."""

import asyncio
import heapq
import itertools
import json
import os
import re
import stat
import uuid
from contextvars import ContextVar
from typing import Callable

from aiohttp import web
from sqlalchemy.exc import SQLAlchemyError

from appdaemon import auth as auth_module
from appdaemon.exceptions import RequestHandlerException
from appdaemon.authorization import AUTHENTICATED, LOGS_READ, PUBLIC, STATE_READ, authorize_runtime
from appdaemon.auth import RuntimeAuthorizationChange
from appdaemon.stream.auth_management import audit_denial
from appdaemon.http_auth import SESSION_COOKIE, ManagedHTTPAuth, _SESSION_PATTERN, _TOKEN_PATTERN
from appdaemon.request_security import request_security
from appdaemon.stream.adstream import ADStream, RequestHandler, STREAM_PROTOCOL_VERSION
from appdaemon.stream.ws_handler import OutboundMessageTooLarge
from appdaemon import utils


class ManagedADStream(ADStream):
    """WebSocket-only managed stream."""

    MAX_PENDING_DELIVERIES = 128

    def __init__(
        self,
        ad,
        app,
        transport,
        *,
        allow_legacy_password=False,
        max_connections=256,
        handshake_timeout=30,
        max_outbound_bytes=16 * 1024 * 1024,
    ):
        if transport != "ws":
            raise ValueError("Managed stream authentication requires WebSocket transport")
        if allow_legacy_password and not ad.auth.legacy_compatibility_available:
            raise ValueError("Legacy compatibility requires a configured password")
        self.allow_legacy_password = allow_legacy_password
        self.max_connections = max_connections
        self.handshake_timeout = handshake_timeout
        self.max_outbound_bytes = max_outbound_bytes
        super().__init__(ad, app, transport)
        self._by_user = {}
        self._by_credential = {}
        self._deadlines = {}
        self._deadline_heap = []
        self._deadline_sequence = itertools.count()
        self._deadline_timer = None
        self._close_tasks = set()
        self._shutting_down = False
        self.AD.auth.add_runtime_listener(self._runtime_changed)
        app.on_shutdown.append(self._shutdown)

    async def on_connect(self, request):
        if self._shutting_down or len(self.handlers) >= self.max_connections:
            raise web.HTTPServiceUnavailable(text="Managed stream connection limit reached", headers={"Retry-After": "30"})
        return await super().on_connect(request)

    def _create_handler(self, handle, request):
        return ManagedRequestHandler(self.AD, self, handle, request)

    def _register(self, handler):
        context = handler.auth_context
        if context is None or context.user_id is None:
            return
        self._by_user.setdefault(context.user_id, set()).add(handler)
        if context.credential_id is not None:
            self._by_credential.setdefault((context.method, context.credential_id), set()).add(handler)
        self._schedule_deadline(handler)

    def _unregister(self, handler):
        handler._cancel_handshake_timeout()
        with self.handlers_lock:
            self.handlers.pop(handler.handle, None)
        context = handler.auth_context
        if context is not None and context.user_id is not None:
            for index, key in (
                (self._by_user, context.user_id),
                (self._by_credential, (context.method, context.credential_id)),
            ):
                entries = index.get(key)
                if entries is not None:
                    entries.discard(handler)
                    if not entries:
                        del index[key]
        self._deadlines.pop(handler.handle, None)
        self._compact_deadlines()
        self._arm_deadline()

    def _runtime_changed(self, change: RuntimeAuthorizationChange):
        if change.unrecoverable:
            for handlers in list(self._by_user.values()):
                for handler in tuple(handlers):
                    handler._invalidate("runtime_unavailable")
            return
        affected = set()
        for user_id in change.users | change.identity_users:
            affected.update(self._by_user.get(user_id, ()))
        for token_id in change.tokens:
            affected.update(self._by_credential.get(("access_token", token_id), ()))
        for session_id in change.sessions:
            affected.update(self._by_credential.get(("session", session_id), ()))
        for handler in affected:
            identity = self.AD.auth.resolve_runtime_identity(handler.auth_context)
            if identity is None:
                context = handler.auth_context
                expired = (context.method == "access_token" and context.credential_id in change.expired_tokens) or (context.method == "session" and context.credential_id in change.expired_sessions)
                reason = "credential_expired" if expired else ("user_invalid" if context.user_id in change.users else "credential_invalid")
                handler._invalidate(reason)
            elif (identity[0].effective_capabilities, identity[1]) != handler._authorization:
                handler._invalidate("permission_changed")
            elif handler.auth_context.user_id in change.identity_users:
                if asyncio.current_task() in handler._active_requests:
                    handler._identity_refresh_pending = True
                else:
                    handler._invalidate("identity_changed")
            else:
                self._schedule_deadline(handler)

    def _schedule_deadline(self, handler):
        if handler._invalidated or handler.auth_context is None or not self.AD.auth.runtime_available:
            return
        deadline = self.AD.auth.runtime_credential_deadline(handler.auth_context)
        self._deadlines.pop(handler.handle, None)
        if deadline is not None:
            entry = (deadline.timestamp(), next(self._deadline_sequence), handler.handle)
            self._deadlines[handler.handle] = entry
            heapq.heappush(self._deadline_heap, entry)
        self._compact_deadlines()
        self._arm_deadline()

    def _compact_deadlines(self):
        if len(self._deadline_heap) > 2 * len(self._deadlines) + 64:
            self._deadline_heap = list(self._deadlines.values())
            heapq.heapify(self._deadline_heap)

    def _arm_deadline(self):
        if self._deadline_timer is not None:
            self._deadline_timer.cancel()
            self._deadline_timer = None
        while self._deadline_heap and self._deadlines.get(self._deadline_heap[0][2]) != self._deadline_heap[0]:
            heapq.heappop(self._deadline_heap)
        if self._deadline_heap and not self._shutting_down:
            delay = max(0, self._deadline_heap[0][0] - auth_module.utcnow().timestamp())
            self._deadline_timer = asyncio.get_running_loop().call_later(delay, self._expire_due)

    def _expire_due(self):
        if self._deadline_timer is not None:
            self._deadline_timer.cancel()
        self._deadline_timer = None
        if not self.AD.auth.runtime_available:
            if self._deadlines and not self._shutting_down:
                self._deadline_timer = asyncio.get_running_loop().call_later(1, self._expire_due)
            return
        now = auth_module.utcnow().timestamp()
        while self._deadline_heap and self._deadline_heap[0][0] <= now:
            entry = heapq.heappop(self._deadline_heap)
            handle = entry[2]
            if self._deadlines.get(handle) != entry:
                continue
            self._deadlines.pop(handle, None)
            handler = self.handlers.get(handle)
            if handler is not None and not handler._invalidated:
                if self.AD.auth.resolve_runtime_identity(handler.auth_context) is None:
                    handler._invalidate("credential_expired")
                else:
                    self._schedule_deadline(handler)
        self._arm_deadline()

    async def process_event(self, data, producer=None):
        with self.handlers_lock:
            handlers = list(self.handlers.values())
        for handler in handlers:
            if not handler.authed or handler._invalidated:
                continue
            kind = "state" if data.get("event_type") == "state_changed" else "event"
            if not handler.subscriptions[kind]:
                continue
            if len(handler._pending_deliveries) >= self.MAX_PENDING_DELIVERIES:
                handler._invalidate("slow_consumer")
                continue
            task = self.AD.create_task(handler._event(data, producer))
            handler._pending_deliveries.add(task)
            task.add_done_callback(handler._delivery_finished)

    def _track_close(self, task):
        self._close_tasks.add(task)

        def finished(done):
            self._close_tasks.discard(done)
            if not done.cancelled() and (error := done.exception()) is not None:
                self.logger.error("Stream closure failed: %s", type(error).__name__)

        task.add_done_callback(finished)

    async def _shutdown(self, _app):
        self._shutting_down = True
        self.AD.auth.remove_runtime_listener(self._runtime_changed)
        if self._deadline_timer is not None:
            self._deadline_timer.cancel()
            self._deadline_timer = None
        handlers = tuple(self.handlers.values())
        pending = [task for handler in handlers for task in handler._pending_deliveries]
        for handler in handlers:
            handler._invalidate("shutdown", audit=False)
        if self._close_tasks:
            close_tasks = tuple(self._close_tasks)
            await asyncio.gather(*close_tasks, return_exceptions=True)
            self._close_tasks.difference_update(close_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._deadlines.clear()
        self._deadline_heap.clear()


class ManagedRequestHandler(RequestHandler):
    def __init__(self, ad, adstream, handle, request):
        super().__init__(ad, adstream, handle, request)
        security = request_security(request)
        self.source = security.client
        self._peer = security.peer
        self._pending_client_name = None
        self.auth_context = None
        self.authed = False
        self._upgrade_request = request
        self._session_id = None
        self._invalidated = False
        self._authorization = None
        self._pending_deliveries = set()
        self._active_requests = set()
        self._identity_refresh_pending = False
        self._state_feeds = {}
        self._log_feeds = {}
        self.stream.compress = False
        self.stream.max_outbound_bytes = adstream.max_outbound_bytes
        self._handshake_timer = asyncio.get_running_loop().call_later(adstream.handshake_timeout, self._authentication_timeout)
        self._delivery_policy = ContextVar("managed_stream_policy", default=PUBLIC)
        self._subscription_check: ContextVar[Callable[[], bool] | None] = ContextVar("managed_stream_subscription", default=None)

    def _cancel_handshake_timeout(self):
        if self._handshake_timer is not None:
            self._handshake_timer.cancel()
            self._handshake_timer = None

    def _authentication_timeout(self):
        self._handshake_timer = None
        if not self.authed:
            name = self._pending_client_name
            if name is not None:
                name = re.sub(r"ad_at_[A-Za-z0-9_-]{43}|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])", "[redacted]", name)
            self.logger.info(
                "Managed stream authentication timed out (peer=%s, client=%s)",
                json.dumps(self._peer, ensure_ascii=True) if self._peer is not None else "unknown",
                json.dumps(name, ensure_ascii=True) if name is not None else "unknown",
            )
            self._invalidate("authentication_timeout")

    async def _request(self, msg):
        if not isinstance(msg, dict):
            return
        task = asyncio.current_task()
        if task is not None:
            self._active_requests.add(task)
        request_type = msg.get("request_type")
        policy = self._request_policy(request_type, msg.get("data", {})) if isinstance(request_type, str) else PUBLIC
        token = self._delivery_policy.set(policy)
        try:
            return await self._managed_request(msg)
        finally:
            self._delivery_policy.reset(token)
            if task is not None:
                self._active_requests.discard(task)
            if self._identity_refresh_pending:
                self._identity_refresh_pending = False
                self._invalidate("identity_changed")

    async def _managed_request(self, msg):
        if self._invalidated:
            return
        if msg.get("request_type") != "hello":
            if not self.authed:
                if isinstance(msg.get("request_type"), str):
                    if msg["request_type"] == "auth_manage":
                        await audit_denial(self.AD.auth, self.auth_context, msg.get("data"), self.source, "unauthorized")
                    return await self._response_error(msg, "unauthorized", error_code="unauthorized")
                return
            if self.auth_context is not None and not self.auth_context.method.startswith("legacy.") and not self.AD.auth.runtime_available:
                return await self._response_error(msg, "Authorization unavailable", error_code="unavailable")
            if self._session_id is not None:
                try:
                    if not await self.AD.auth.record_session_activity_by_id(self._session_id):
                        if not self.AD.auth.runtime_available:
                            return await self._response_error(msg, "Authorization unavailable", error_code="unavailable")
                        self._invalidate("credential_invalid")
                        return
                    self.adstream._schedule_deadline(self)
                except SQLAlchemyError as error:
                    self.logger.error("Stream session activity failed: %s", type(error).__name__)
                    return await self._response_error(msg, "Session activity unavailable")
        return await super()._request(msg)

    def _delivery_finished(self, task):
        self._pending_deliveries.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self.logger.error("Stream delivery failed: %s", type(error).__name__)

    def _invalidate(self, reason, *, audit=True):
        if self._invalidated:
            return
        self._invalidated = True
        self.authed = False
        self.subscriptions["state"].clear()
        self.subscriptions["event"].clear()
        self._clear_state_feeds()
        self._clear_log_feeds()
        self.adstream._unregister(self)
        for task in tuple(self._pending_deliveries):
            task.cancel()
        current = asyncio.current_task()
        for task in tuple(self._active_requests):
            if task is not current:
                task.cancel()
        task = self.AD.own_task(asyncio.create_task(self._close_invalidated(reason, audit)))
        self.adstream._track_close(task)

    async def _close_invalidated(self, reason, audit):
        try:
            if audit and self.auth_context is not None:
                await self.AD.auth.audit_stream_invalidation(self.auth_context, source=self.source, reason=reason)
        finally:
            if self.stream.ws is not None:
                try:
                    async with asyncio.timeout(2):
                        code = 1001 if reason == "shutdown" else 1013 if reason in ("state_feed_resync", "log_feed_resync") else 1008
                        await self.stream.ws.close(code=code, message=reason.encode("ascii") if code == 1013 else b"")
                except TimeoutError:
                    self.logger.warning("Timed out closing stream connection")
                    transport = getattr(self.stream.request, "transport", None)
                    if transport is not None:
                        transport.close()

    async def _on_disconnect(self):
        self.adstream._unregister(self)
        self._clear_state_feeds()
        self._clear_log_feeds()
        for task in tuple(self._pending_deliveries):
            task.cancel()
        await super()._on_disconnect()

    def _clear_state_feeds(self):
        for handle in tuple(self._state_feeds):
            self._remove_state_feed(handle)

    def _remove_state_feed(self, handle):
        entry = self._state_feeds.pop(handle, None)
        if entry is not None:
            subscription, task = entry
            self.AD.state._state_feed.unsubscribe(subscription)
            if task is not None and task is not asyncio.current_task():
                task.cancel()

    async def get_log_sources(self, data, request_id):
        if not isinstance(data, dict) or data:
            raise RequestHandlerException("log source discovery requires empty data")
        return self.AD.logging.get_log_sources()

    async def get_log_file(self, data, request_id):
        if not isinstance(data, dict) or set(data) - {"source", "max_bytes"}:
            raise RequestHandlerException("invalid log file request")
        source = data.get("source")
        limit = data.get("max_bytes", 65536)
        if not isinstance(source, str) or not source or type(limit) is not int or not 1 <= limit <= 262144:
            raise RequestHandlerException("invalid log file request")
        sources = {item["id"]: item["canonical_id"] for item in self.AD.logging.get_log_sources()}
        canonical = sources.get(source)
        if canonical is None:
            raise RequestHandlerException("log source is unavailable")
        filename = self.AD.logging.config[canonical]["filename"]
        if filename in ("STDOUT", "STDERR"):
            raise RequestHandlerException("file history is unavailable for this log source")

        def read_file():
            fd = os.open(filename, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise OSError("not a regular file")
                offset = max(0, info.st_size - limit)
                os.lseek(fd, offset, os.SEEK_SET)
                return {"source": canonical, "text": os.read(fd, limit).decode("utf-8", errors="replace"), "truncated": offset > 0}
            finally:
                os.close(fd)

        try:
            return await self.AD.run_in_executor(read_file)
        except OSError:
            raise RequestHandlerException("log file is unavailable") from None

    def _clear_log_feeds(self):
        for handle in tuple(self._log_feeds):
            self._remove_log_feed(handle)

    def _remove_log_feed(self, handle):
        entry = self._log_feeds.pop(handle, None)
        if entry is not None:
            subscription, task = entry
            self.AD.logging.log_history.unsubscribe(subscription)
            if task is not None and task is not asyncio.current_task():
                task.cancel()

    async def listen_log_feed(self, data, request_id):
        if not isinstance(data, dict) or set(data) - {"epoch", "after"} or not isinstance(request_id, str) or not request_id:
            raise RequestHandlerException("invalid log feed request")
        epoch, after = data.get("epoch"), data.get("after")
        if (epoch is None) != (after is None) or (
            epoch is not None and (not isinstance(epoch, str) or not epoch or type(after) is not int or not 0 <= after <= 9007199254740991)
        ):
            raise RequestHandlerException("invalid log feed cursor")
        if self._log_feeds:
            raise RequestHandlerException("log feed subscription limit reached")
        handle = uuid.uuid4().hex
        subscription, snapshot = self.AD.logging.log_history.subscribe(epoch, after)
        self._log_feeds[handle] = (subscription, None)
        return {"handle": handle, **snapshot}

    async def cancel_log_feed(self, data, request_id):
        if not isinstance(data, dict) or set(data) != {"handle"} or not isinstance(data["handle"], str) or data["handle"] not in self._log_feeds:
            raise RequestHandlerException("invalid log feed handle")
        self._remove_log_feed(data["handle"])
        return True

    async def listen_state_feed(self, data, request_id):
        if not isinstance(data, dict) or data or not isinstance(request_id, str) or not request_id:
            raise RequestHandlerException("state feed requires a request_id and empty data")
        if len(self._state_feeds) >= 16:
            raise RequestHandlerException("state feed subscription limit reached")
        handle = uuid.uuid4().hex
        from appdaemon.stream.app_inspection import safe_legacy_app_identities
        from appdaemon.stream.state_security import external_state
        identities = await safe_legacy_app_identities(self.AD)
        subscription, snapshot = self.AD.state._state_feed.subscribe(self.AD.state.state, self._invalidate)
        snapshot["state"] = external_state(snapshot["state"], identities=identities)
        self._state_feeds[handle] = (subscription, None)
        return {"handle": handle, **snapshot}

    async def cancel_state_feed(self, data, request_id):
        if not isinstance(data, dict) or not isinstance(data.get("handle"), str):
            raise RequestHandlerException("invalid state feed handle")
        if data["handle"] not in self._state_feeds:
            raise RequestHandlerException("unknown state feed handle")
        self._remove_state_feed(data["handle"])
        return True

    async def _response_success(self, msg, data=None):
        if msg["request_type"] == "listen_log_feed":
            handle = data["handle"]
            try:
                await self.stream.sendclient(
                    {"response_type": "listen_log_feed", "response_id": msg["request_id"],
                     "response_success": True, "data": data, "request": self._response_request(msg)},
                    guard=lambda: not self._invalidated and authorize_runtime(self.AD.auth, self.auth_context, LOGS_READ, legacy_allowed=True),
                    strict=True,
                )
                if not authorize_runtime(self.AD.auth, self.auth_context, LOGS_READ, legacy_allowed=True):
                    self._invalidate("credential_invalid")
                    return
                if handle in self._log_feeds and not self._invalidated:
                    subscription, _ = self._log_feeds[handle]
                    task = self.AD.create_task(self._deliver_log_feed(handle, subscription, msg["request_id"], data["epoch"], data["sequence"]))
                    self._log_feeds[handle] = (subscription, task)
                    self._pending_deliveries.add(task)
                    task.add_done_callback(self._delivery_finished)
            except Exception as error:
                self.logger.error("Log feed snapshot delivery failed: %s", type(error).__name__)
                self._remove_log_feed(handle)
                self._invalidate("log_feed_resync")
            return
        if msg["request_type"] != "listen_state_feed":
            return await super()._response_success(msg, data)
        handle = data["handle"]
        try:
            await self.stream.sendclient(
                {"response_type": "listen_state_feed", "response_id": msg["request_id"],
                 "response_success": True, "data": data, "request": self._response_request(msg)},
                guard=lambda: not self._invalidated and authorize_runtime(self.AD.auth, self.auth_context, STATE_READ, legacy_allowed=True),
                strict=True,
            )
        except Exception as error:
            self.logger.error("State feed snapshot delivery failed: %s", type(error).__name__)
            self._remove_state_feed(handle)
            self._invalidate("state_feed_resync")
            return
        if not authorize_runtime(self.AD.auth, self.auth_context, STATE_READ, legacy_allowed=True):
            self._invalidate("credential_invalid")
            return
        if handle in self._state_feeds and not self._invalidated:
            subscription, _ = self._state_feeds[handle]
            task = self.AD.create_task(self._deliver_state_feed(handle, subscription, msg["request_id"]))
            self._state_feeds[handle] = (subscription, task)
            self._pending_deliveries.add(task)
            task.add_done_callback(self._delivery_finished)

    async def _deliver_state_feed(self, handle, subscription, request_id):
        from appdaemon.stream.app_inspection import safe_legacy_app_identities
        from appdaemon.stream.state_security import external_change, has_state_arguments
        try:
            while True:
                change = await subscription.get()
                needs_identity = change.get("namespace") == "admin" and (
                    change.get("kind") == "namespace"
                    or (change.get("kind") == "upsert" and has_state_arguments(change.get("value")))
                )
                identities = await safe_legacy_app_identities(self.AD) if needs_identity else {}
                change = external_change(change, identities)
                await self.stream.sendclient(
                    {"response_type": "state_feed_update", "response_id": request_id,
                     "data": {"handle": handle, **change}},
                    guard=lambda: not self._invalidated and handle in self._state_feeds
                    and authorize_runtime(self.AD.auth, self.auth_context, STATE_READ, legacy_allowed=True),
                    strict=True,
                )
                if not authorize_runtime(self.AD.auth, self.auth_context, STATE_READ, legacy_allowed=True):
                    self._invalidate("credential_invalid")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.error("State feed delivery failed: %s", type(error).__name__)
            self._invalidate("state_feed_resync")

    async def _deliver_log_feed(self, handle, subscription, request_id, epoch, sequence):
        try:
            while True:
                update = await subscription.get(epoch, sequence)
                await self.stream.sendclient(
                    {"response_type": "log_feed_update", "response_id": request_id, "data": {"handle": handle, **update}},
                    guard=lambda: not self._invalidated and handle in self._log_feeds
                    and authorize_runtime(self.AD.auth, self.auth_context, LOGS_READ, legacy_allowed=True),
                    strict=True,
                )
                if not authorize_runtime(self.AD.auth, self.auth_context, LOGS_READ, legacy_allowed=True):
                    self._invalidate("credential_invalid")
                    return
                epoch, sequence = update["epoch"], update["sequence"]
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.error("Log feed delivery failed: %s", type(error).__name__)
            self._invalidate("log_feed_resync")

    async def _event(self, data, producer=None):
        policy = PUBLIC
        if self.auth_context is not None and not self.auth_context.method.startswith("legacy."):
            policy = self._event_policy(data, producer)
        token = self._delivery_policy.set(policy)
        try:
            await super()._event(data, producer)
        finally:
            self._delivery_policy.reset(token)

    async def _respond_subscription(self, data, kind, handle, subscription):
        token = self._subscription_check.set(lambda: self.subscriptions[kind].get(handle) is subscription)
        try:
            await self._respond(data)
        finally:
            self._subscription_check.reset(token)

    async def _respond(self, data):
        policy = self._delivery_policy.get()
        if data.get("response_success") is False:
            policy = AUTHENTICATED if self.authed else PUBLIC
        subscription_check = self._subscription_check.get()

        def guard():
            return (
                not self._disconnected
                and not self._invalidated
                and (subscription_check is None or subscription_check())
                and authorize_runtime(self.AD.auth, self.auth_context, policy, legacy_allowed=True)
            )

        try:
            await self.stream.sendclient(data, guard=guard)
        except OutboundMessageTooLarge:
            self.logger.warning("Closing managed stream after outbound message exceeded %s bytes", self.adstream.max_outbound_bytes)
            self._invalidate("message_too_large")

    async def hello(self, data, request_id):
        if self.authed:
            raise RequestHandlerException("already authenticated; reconnect to change identity")
        upgrade_request = self._upgrade_request
        if upgrade_request is None:
            raise RequestHandlerException("stream authentication is unavailable")
        if not isinstance(data, dict):
            raise RequestHandlerException("invalid hello data")
        try:
            if len(json.dumps(data, ensure_ascii=True)) > 8192:
                raise RequestHandlerException("invalid hello data")
        except (TypeError, ValueError, RecursionError):
            raise RequestHandlerException("invalid hello data") from None
        client_name = data.get("client_name")
        if not isinstance(client_name, str) or not client_name or len(client_name) > 256:
            raise RequestHandlerException("client_name required")
        self._pending_client_name = client_name
        if not self.AD.auth.rate_limiter.admit(self.source or "<unknown>"):
            await self.AD.auth.audit_stream_authentication(None, method="stream", source=self.source, failure_category="rate_limited")
            raise RequestHandlerException("authorization failed")
        try:
            context = None
            session_id = None
            method = "stream"
            category = "invalid_credentials"
            legacy_attempt = False
            if "token" in data:
                method = "access_token"
                token = data["token"]
                if isinstance(token, str) and _TOKEN_PATTERN.fullmatch(token):
                    context = await self.AD.auth.validate_access_token(token)
            elif SESSION_COOKIE in upgrade_request.cookies:
                method = "session"
                cookie = upgrade_request.cookies[SESSION_COOKIE]
                if "Origin" not in upgrade_request.headers or not ManagedHTTPAuth._same_origin(upgrade_request):
                    category = "invalid_origin"
                elif _SESSION_PATTERN.fullmatch(cookie):
                    context = await self.AD.auth.validate_session(cookie)
                    if context is not None and await self.AD.auth.record_session_activity(cookie):
                        context = await self.AD.auth.validate_session(cookie)
                        if context is not None:
                            session_id = context.credential_id
                    else:
                        context = None
            elif self.adstream.allow_legacy_password:
                legacy_attempt = True
                password = data.get("password")
                if isinstance(password, str) and (password.startswith("ad_at_") or _SESSION_PATTERN.fullmatch(password)):
                    legacy_attempt = False
                else:
                    context = await self.AD.auth.authenticate_legacy_stream(password=password, cookie=data.get("cookie"), source=self.source)
            if context is None:
                if not legacy_attempt:
                    await self.AD.auth.audit_stream_authentication(None, method=method, source=self.source, failure_category=category)
                raise RequestHandlerException("authorization failed")
            identity = await self.AD.auth.describe_identity(context)
            if identity is None:
                raise RequestHandlerException("authorization failed")
            self.stream.set_client_name(client_name)
            await self.AD.events.process_event(
                "admin",
                {
                    "event_type": "stream_connected",
                    "data": {"client_name": client_name},
                },
            )
            if not legacy_attempt:
                await self.AD.auth.audit_stream_authentication(context, method=method, source=self.source)
                current = self.AD.auth.resolve_runtime_identity(context)
                if current is None or (current[0].effective_capabilities != context.effective_capabilities or current[1] != identity["is_administrator"]):
                    raise RequestHandlerException("authorization failed")
                context = current[0]
            self.client_name = client_name
            self.auth_context = context
            self._session_id = session_id
            self._upgrade_request = None
            self.authed = True
            self._cancel_handshake_timeout()
            self._authorization = (context.effective_capabilities, identity["is_administrator"])
            self.adstream._register(self)
            self.access.info("New Stream client connected")
            supervisor = self.AD.runtime_supervisor
            self._runtime_reload_negotiated = (
                not legacy_attempt and identity["is_administrator"] and supervisor is not None
                and supervisor.journal is not None and not supervisor.journal_error and self.AD is supervisor.active
            )
            requested_features = data.get("features", [])
            self._configuration_negotiated = (
                not legacy_attempt and identity["is_administrator"]
                and self.AD.configuration_management is not None
                and isinstance(requested_features, list)
                and "config_management_v1" in requested_features
            )
            return {
                "version": utils.__version__,
                "stream_version": STREAM_PROTOCOL_VERSION,
                "features": [
                    "ui_contributions", "auth_management_uuid_v1", "ordered_state_feed_v1",
                    "admin_mutations_v1", "admin_services_v1", "log_sources_v1",
                    "structured_logs_v1", "admin_runtime_inspection_v1", "admin_scheduler_clock_v1",
                    "admin_app_args_redacted_v1", "admin_apps_inspection_v1", "admin_plugins_inspection_v1",
                    "admin_callback_args_redacted_v1",
                    "admin_app_lifecycle_v1",
                    "admin_app_lifecycle_impact_v1",
                    "admin_app_dependency_status_v1",
                    "admin_plugin_lifecycle_v1",
                    "admin_plugin_lifecycle_impact_v1",
                ] + ([] if legacy_attempt else [
                    "admin_extensions_inspection_v1",
                    "admin_extension_enablement_v1",
                ]) + (["admin_runtime_reload_v1"] if self._runtime_reload_negotiated else [])
                + (["config_management_v1"] if self._configuration_negotiated else []),
                **({"runtime": supervisor.metadata()} if self._runtime_reload_negotiated else {}),
                "auth": identity,
            }
        finally:
            self.AD.auth.rate_limiter.release()
