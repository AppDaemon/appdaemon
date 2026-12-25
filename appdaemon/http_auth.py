"""Managed HTTP authentication and middleware."""

import json
import re
import secrets
from collections.abc import Awaitable, Callable
from functools import wraps
from pathlib import Path
from typing import Concatenate, ParamSpec, TypeVar
from urllib.parse import parse_qsl, urlsplit

from aiohttp import web
from aiohttp.web_urldispatcher import StaticResource, SystemRoute
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.exc import SQLAlchemyError

from .auth import AuthContext, AuthenticationError, AuthManager
from .authorization import ADMINISTRATOR, AuthenticationRequired, AuthorizationDenied, authorize, external_authorization_handled
from .http import AUTH_CONTEXT_KEY, MANAGED_AUTH_KEY
from .request_security import RequestSecurityResolver, request_security, set_request_security

SESSION_COOKIE = "ad_session"
CSRF_COOKIE = "ad_csrf"
MAX_LOGIN_BODY = 8192
_CSRF_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_SESSION_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_TOKEN_PATTERN = re.compile(r"ad_at_[A-Za-z0-9_-]{43}\Z")

_P = ParamSpec("_P")
_T = TypeVar("_T")


def _auth_flow(handler: _T) -> _T:
    setattr(handler, "__managed_auth_flow__", True)
    return external_authorization_handled(handler)


def _safe_storage_errors(
    handler: Callable[Concatenate["ManagedHTTPAuth", _P], Awaitable[_T]],
) -> Callable[Concatenate["ManagedHTTPAuth", _P], Awaitable[_T]]:
    @wraps(handler)
    async def wrapped(self: "ManagedHTTPAuth", *args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await handler(self, *args, **kwargs)
        except SQLAlchemyError as exc:
            self.auth.logger.error("HTTP authentication storage error: %s", type(exc).__name__)
            raise web.HTTPServiceUnavailable(text="Authentication service unavailable") from None

    return wrapped


class ManagedHTTPAuth:
    """Managed authentication handlers and shared dispatch middleware."""

    def __init__(
        self, auth: AuthManager, *, allow_legacy_password: bool = False, public_static_paths: frozenset[str] = frozenset(),
        trusted_proxies: list[str] | tuple[str, ...] = (),
    ) -> None:
        if allow_legacy_password and not auth.legacy_compatibility_available:
            raise ValueError("Legacy compatibility requires a configured password")
        self.auth = auth
        self.allow_legacy_password = allow_legacy_password
        self.public_static_paths = public_static_paths
        self.request_resolver = RequestSecurityResolver(trusted_proxies)
        self._limiter = auth.rate_limiter
        self._template = Environment(
            loader=FileSystemLoader(Path(__file__).parent / "assets" / "templates"),
            autoescape=select_autoescape(default=True),
        ).get_template("logon.jinja2")

    @staticmethod
    def _response(data: dict, status: int = 200) -> web.Response:
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _set_csrf_cookie(response: web.StreamResponse, token: str, request: web.Request) -> None:
        response.set_cookie(CSRF_COOKIE, token, httponly=False, secure=request_security(request).scheme == "https", samesite="Strict", path="/")

    @web.middleware
    async def middleware(self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        """Attach managed identity before shared HTTP dispatch in isolated applications."""
        set_request_security(request, self.request_resolver)
        if getattr(handler, "__managed_auth_flow__", False):
            return await handler(request)
        if request.path != "/stream":
            route = request.match_info.route
            resource = getattr(route, "resource", None)
            public_static = isinstance(resource, StaticResource) and resource.canonical in self.public_static_paths
            if public_static or getattr(handler, "__public_static_route__", False):
                request[MANAGED_AUTH_KEY] = True
                return await handler(request)
            context = await self.authenticate(request)
            if context is None and ("Authorization" in request.headers or SESSION_COOKIE in request.cookies):
                return self._response({"error": "Unauthorized"}, 401)
            if not (getattr(handler, "__external_authorization_handled__", False) or isinstance(route, SystemRoute)):
                try:
                    await authorize(
                        self.auth,
                        context,
                        ADMINISTRATOR,
                        operation="http.unclassified",
                        source=request_security(request).client,
                        legacy_allowed=True,
                    )
                except AuthenticationRequired:
                    return self._response({"error": "Unauthorized"}, 401)
                except AuthorizationDenied:
                    return self._response({"error": "Forbidden"}, 403)
                except SQLAlchemyError as error:
                    self.auth.logger.error("HTTP authorization failed: %s", type(error).__name__)
                    return self._response({"error": "Authorization unavailable"}, 503)
        return await handler(request)

    @staticmethod
    def _same_origin(request: web.Request) -> bool:
        if len(request.headers.getall("Origin", [])) > 1 or len(request.headers.getall("Referer", [])) > 1:
            return False
        origin = request.headers.get("Origin")
        candidate = origin if origin is not None else request.headers.get("Referer")
        if not candidate or candidate == "null":
            return False
        try:
            supplied = urlsplit(candidate)
            expected = urlsplit(request_security(request).origin)
            if supplied.username is not None or supplied.password is not None:
                return False
            if origin is not None and (supplied.path not in ("", "/") or supplied.query or supplied.fragment):
                return False
            supplied_port = supplied.port if supplied.port is not None else (443 if supplied.scheme == "https" else 80)
            expected_port = expected.port if expected.port is not None else (443 if expected.scheme == "https" else 80)
            return (
                supplied.scheme in ("http", "https")
                and supplied.scheme == expected.scheme
                and supplied.hostname is not None
                and expected.hostname is not None
                and supplied.hostname == expected.hostname
                and supplied_port == expected_port
            )
        except (ValueError, web.HTTPBadRequest):
            return False

    @classmethod
    def _csrf_valid(cls, request: web.Request, token: object) -> bool:
        cookie = request.cookies.get(CSRF_COOKIE, "")
        return (
            cls._same_origin(request)
            and isinstance(token, str)
            and _CSRF_PATTERN.fullmatch(cookie) is not None
            and _CSRF_PATTERN.fullmatch(token) is not None
            and secrets.compare_digest(cookie, token)
        )

    @_auth_flow
    async def csrf(self, request: web.Request) -> web.Response:
        token = secrets.token_urlsafe(32)
        response = self._response({"csrf_token": token})
        self._set_csrf_cookie(response, token, request)
        return response

    @_auth_flow
    async def login_page(self, request: web.Request) -> web.Response:
        token = secrets.token_urlsafe(32)
        response = web.Response(
            text=self._template.render(managed=True, csrf_token=token),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )
        self._set_csrf_cookie(response, token, request)
        return response

    @staticmethod
    async def _login_payload(request: web.Request) -> dict | None:
        if request.content_type not in ("application/json", "application/x-www-form-urlencoded"):
            return None
        body = bytearray()
        async for chunk in request.content.iter_chunked(4096):
            body.extend(chunk)
            if len(body) > MAX_LOGIN_BODY:
                return None
        try:
            text = body.decode("utf-8")
            if request.content_type == "application/json":
                data = json.loads(text)
                return data if isinstance(data, dict) else None
            pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=True, errors="strict")
            if len({key for key, _ in pairs}) != len(pairs):
                return None
            return dict(pairs)
        except (ValueError, UnicodeError, RecursionError):
            return None

    @_auth_flow
    @_safe_storage_errors
    async def login(self, request: web.Request) -> web.StreamResponse:
        data = await self._login_payload(request)
        if data is None:
            return self._response({"error": "Invalid request"}, 400)
        csrf = request.headers.get("X-CSRF-Token", data.get("csrf_token"))
        if not self._csrf_valid(request, csrf):
            await self.auth.audit_http_rejection("csrf", source=request_security(request).client)
            return self._response({"error": "Forbidden"}, 403)
        username, password = data.get("username"), data.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            return self._response({"error": "Invalid request"}, 400)
        try:
            valid_size = 0 < len(username.encode("utf-8")) <= 255 and 0 < len(password.encode("utf-8")) <= 4096
        except UnicodeError:
            valid_size = False
        if not valid_size:
            return self._response({"error": "Invalid request"}, 400)
        if not self._limiter.admit(request_security(request).client or "<unknown>", username):
            await self.auth.audit_http_rejection("rate_limited", source=request_security(request).client)
            response = self._response({"error": "Too many attempts"}, 429)
            response.headers["Retry-After"] = "60"
            return response
        try:
            try:
                context, credential = await self.auth.login(username, password, source=request_security(request).client)
            except AuthenticationError:
                if request.content_type == "application/x-www-form-urlencoded":
                    return web.Response(
                        text=self._template.render(managed=True, csrf_token=csrf, auth_error=True),
                        status=401,
                        content_type="text/html",
                        headers={"Cache-Control": "no-store"},
                    )
                return self._response({"error": "Invalid credentials"}, 401)
        finally:
            self._limiter.release()
        request[AUTH_CONTEXT_KEY] = context
        if request.content_type == "application/x-www-form-urlencoded":
            response = web.Response(status=303, headers={"Location": "/", "Cache-Control": "no-store"})
        else:
            response = self._response({"authenticated": True})
        lifetime = self.auth.session_max_lifetime
        response.set_cookie(
            SESSION_COOKIE,
            credential,
            httponly=True,
            secure=request_security(request).scheme == "https",
            samesite="Strict",
            path="/",
            max_age=lifetime if lifetime else None,
        )
        return response

    @_safe_storage_errors
    async def authenticate(self, request: web.Request) -> AuthContext | None:
        request[MANAGED_AUTH_KEY] = True
        authorization = request.headers.get("Authorization")
        if authorization is not None:
            parts = authorization.split()
            if len(parts) != 2 or parts[0].lower() != "bearer" or _TOKEN_PATTERN.fullmatch(parts[1]) is None:
                await self.auth.audit_http_rejection("invalid_bearer", source=request_security(request).client)
                return None
            context = await self.auth.validate_access_token(parts[1])
            if context is None:
                await self.auth.audit_http_rejection("invalid_bearer", source=request_security(request).client)
                return None
        elif SESSION_COOKIE in request.cookies:
            credential = request.cookies[SESSION_COOKIE]
            if _SESSION_PATTERN.fullmatch(credential) is None:
                await self.auth.audit_http_rejection("invalid_session", source=request_security(request).client)
                return None
            context = await self.auth.validate_session(credential)
            if context is None:
                await self.auth.audit_http_rejection("invalid_session", source=request_security(request).client)
                return None
            if request.method not in ("GET", "HEAD", "OPTIONS") and not self._csrf_valid(request, request.headers.get("X-CSRF-Token")):
                await self.auth.audit_http_rejection("csrf", source=request_security(request).client)
                raise web.HTTPForbidden(text="Forbidden")
            if not await self.auth.record_session_activity(credential):
                return None
            context = await self.auth.validate_session(credential)
            if context is None:
                return None
        elif self.allow_legacy_password:
            header, query = request.headers.get("x-ad-access"), request.query.get("api_password")
            if "adcreds" not in request.cookies and any(value is not None and (value.startswith("ad_at_") or _SESSION_PATTERN.fullmatch(value) is not None) for value in (header, query)):
                return None
            context = await self.auth.authenticate_legacy_http(
                cookie=request.cookies.get("adcreds"),
                header=header,
                query=query,
                source=request_security(request).client,
            )
            if context is not None and context.method == "legacy.cookie" and request.method not in ("GET", "HEAD", "OPTIONS"):
                if not self._csrf_valid(request, request.headers.get("X-CSRF-Token")):
                    await self.auth.audit_http_rejection("csrf", source=request_security(request).client)
                    raise web.HTTPForbidden(text="Forbidden")
        else:
            return None
        if context is not None:
            request[AUTH_CONTEXT_KEY] = context
        return context

    @_auth_flow
    @_safe_storage_errors
    async def identity(self, request: web.Request) -> web.Response:
        context = await self.authenticate(request)
        if context is None:
            return self._response({"error": "Unauthorized"}, 401)
        identity = await self.auth.describe_identity(context)
        if identity is None:
            return self._response({"error": "Unauthorized"}, 401)
        return self._response(identity)

    @_auth_flow
    @_safe_storage_errors
    async def logout(self, request: web.Request) -> web.StreamResponse:
        form = request.content_type == "application/x-www-form-urlencoded"
        data = await self._login_payload(request) if form else {}
        csrf = request.headers.get("X-CSRF-Token", data.get("csrf_token") if data is not None else None)
        if not self._csrf_valid(request, csrf):
            await self.auth.audit_http_rejection("csrf", source=request_security(request).client)
            return self._response({"error": "Forbidden"}, 403)
        credential = request.cookies.get(SESSION_COOKIE)
        if credential and _SESSION_PATTERN.fullmatch(credential) is not None:
            await self.auth.revoke_session_credential(credential)
        if form:
            response = web.Response(status=303, headers={"Location": "/auth/login", "Cache-Control": "no-store"})
        else:
            response = self._response({"authenticated": False})
        response.del_cookie(SESSION_COOKIE, path="/")
        cookie = response.cookies[SESSION_COOKIE]
        cookie["secure"] = request_security(request).scheme == "https"
        cookie["httponly"] = True
        cookie["samesite"] = "Strict"
        return response
