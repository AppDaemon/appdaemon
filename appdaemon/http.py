import asyncio
import json
import os
import re
import ssl
import time
import traceback
import uuid
from socket import gaierror
from typing import TYPE_CHECKING, Any, Callable, Optional
from urllib.parse import urlparse

import feedparser
from aiohttp import web
from aiohttp.abc import AbstractAccessLogger
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.exc import SQLAlchemyError

from . import exceptions as ade
from .auth import AuthContext
from .authorization import (
    ADMINISTRATOR,
    AUTHENTICATED,
    LOGS_READ,
    PUBLIC,
    SERVICE_CALL,
    STATE_READ,
    AuthenticationRequired,
    AuthorizationDenied,
    Policy,
    authorize,
    external_authorization_handled,
)
from . import health
from .admin import Admin
from .dashboard import Dashboard
from .models.config import MainConfig
from .runtime import RuntimeExecutor
from .stream.adstream import ADStream
from .utils.file import find_path
from .utils.functools import convert_json, has_expanded_kwargs
from .utils.threading import run_in_executor
from .request_security import request_security

if TYPE_CHECKING:
    from .appdaemon import AppDaemon

AUTH_CONTEXT_KEY = web.RequestKey("auth_context", AuthContext) if hasattr(web, "RequestKey") else "auth_context"
MANAGED_AUTH_KEY = web.RequestKey("managed_auth_attempted", bool) if hasattr(web, "RequestKey") else "managed_auth_attempted"

HTTP_POLICIES = {
    "get_ad": AUTHENTICATED,
    "get_extensions": ADMINISTRATOR,
    "get_entity": STATE_READ,
    "get_namespace": STATE_READ,
    "get_namespace_entities": STATE_READ,
    "get_namespaces": STATE_READ,
    "get_state": STATE_READ,
    "get_logs": LOGS_READ,
    "get_services": ADMINISTRATOR,
    "call_service": SERVICE_CALL,
    "fire_event": ADMINISTRATOR,
    "call_app_endpoint": AUTHENTICATED,
}


async def _authorize_request(http, request, policy, operation, *, legacy_allowed=True):
    await authorize(
        http.AD.auth,
        request.get(AUTH_CONTEXT_KEY),
        policy,
        operation=operation,
        source=request_security(request).client if request.get(MANAGED_AUTH_KEY, False) is True else request.remote,
        legacy_allowed=legacy_allowed,
    )


class CredentialSafeAccessLogger(AbstractAccessLogger):
    """Log HTTP request paths without query strings or credential-bearing headers."""

    def log(self, request, response, time):
        self.logger.info(
            '%s "%s %s HTTP/%s.%s" %s %s',
            request.remote,
            request.method,
            request.rel_url.raw_path,
            request.version.major,
            request.version.minor,
            response.status,
            response.body_length,
        )


def securedata(myfunc):
    """
    Take care of streams and service calls
    """

    async def wrapper(*args):
        self = args[0]
        request = args[1]
        public_endpoint = (
            myfunc.__name__ == "call_app_endpoint"
            and request.get(MANAGED_AUTH_KEY, False) is True
            and self._is_public_app_handler(request.match_info.get("endpoint"), route=False)
        )
        if public_endpoint or await self.is_authorized(request):
            try:
                if not public_endpoint:
                    await _authorize_request(
                        self, request, HTTP_POLICIES.get(myfunc.__name__, ADMINISTRATOR), f"http.{myfunc.__name__}",
                        legacy_allowed=True,
                    )
                return await myfunc(*args)
            except AuthenticationRequired:
                return web.json_response({"error": "Unauthorized"}, status=401)
            except AuthorizationDenied:
                return web.json_response({"error": "Forbidden"}, status=403)
            except SQLAlchemyError as error:
                self.logger.error("HTTP authorization failed: %s", type(error).__name__)
                return web.json_response({"error": "Authorization unavailable"}, status=503)
        return self.get_response(request, "401", "Unauthorized")

    return external_authorization_handled(wrapper)


def secure(myfunc):
    """
    Take care of screen based security
    """

    async def wrapper(*args):
        self = args[0]
        request = args[1]
        if await self.is_authorized(request, cookie_only=True):
            try:
                await _authorize_request(self, request, ADMINISTRATOR, f"http.{myfunc.__name__}")
                return await myfunc(*args)
            except AuthenticationRequired:
                return await self.forcelogon(request)
            except AuthorizationDenied:
                return web.Response(status=403, text="Forbidden")
            except SQLAlchemyError as error:
                self.logger.error("HTTP authorization failed: %s", type(error).__name__)
                return web.Response(status=503, text="Authorization unavailable")
        return await self.forcelogon(request)

    return external_authorization_handled(wrapper)


def route_secure(myfunc):
    """
    Take care of streams and service calls
    """

    async def wrapper(*args):
        self = args[0]
        request = args[1]
        context = request.get(AUTH_CONTEXT_KEY)
        if (
            request.get(MANAGED_AUTH_KEY, False) is True
            and self._is_public_app_handler(request.match_info.get("route"), route=True)
        ):
            return await myfunc(*args)
        if not isinstance(context, AuthContext) and request.get(MANAGED_AUTH_KEY, False) is not True:
            context = await self.AD.auth.authenticate_legacy_route(
                cookie=request.cookies.get("adcreds"),
                token=request.query.get("token"),
                valid_tokens=self.valid_tokens,
                source=request.remote,
            )
        if context is not None:
            request[AUTH_CONTEXT_KEY] = context
            return await myfunc(*args)
        return self.get_response(request, "401", "Unauthorized")

    return external_authorization_handled(wrapper)


class HTTP:
    """Handles serving the web UI"""

    AD: "AppDaemon"
    """Reference to the AppDaemon container object
    """
    name: str = "_http"
    executor: RuntimeExecutor

    start_event: asyncio.Event

    # def __init__(self, ad: AppDaemon, loop, logging, appdaemon, dashboard, old_admin, admin, api, http):
    def __init__(self, ad: "AppDaemon", main_cfg: MainConfig) -> None:
        self.AD = ad
        self.logger = self.logging.get_child(self.name)
        self.access = self.logging.get_access()

        self.appdaemon = main_cfg.appdaemon

        if main_cfg.hadashboard is not None:
            self.dashboard = main_cfg.hadashboard.model_dump(mode="python", exclude_none=True, by_alias=True)
            self.dashboard_dir = (
                self.AD.config_dir / "dashboards"
                if main_cfg.hadashboard.dashboard_dir is None
                else main_cfg.hadashboard.dashboard_dir
            )  # fmt: skip
        else:
            self.dashboard = None
            self.dashboard_dir = None

        self.old_admin = main_cfg.old_admin
        self.admin = main_cfg.admin
        if main_cfg.http is not None:
            self.http = main_cfg.http.model_dump(mode="json", exclude_none=True, by_alias=True)
        self.api = main_cfg.api
        self.runner = None
        self.site = None
        self._start_task = None
        self.managed_auth = None
        self.managed_mode = main_cfg.auth.mode in {"managed", "managed_legacy"}

        self.template_dir = os.path.join(os.path.dirname(__file__), "assets", "templates")

        self.password = None
        self.valid_tokens = []
        self.url = None
        self.work_factor = 12
        self.ssl_certificate = None
        self.ssl_key = None
        self.transport = "ws"

        self.config_dir = None
        self._process_arg("config_dir", self.dashboard)

        self.static_dirs = {}

        self._process_http(self.http)
        if (cfg := main_cfg.http) is not None and (p := cfg.password) is not None:
            self.password = p.get_secret_value()  # read secret directly
        self.AD.auth.configure_legacy(self.password, self.work_factor)

        self.app_endpoints = {}
        self.app_routes = {}

        self.dashboard_obj = None
        self.admin_obj = None

        self.install_dir = os.path.dirname(__file__)

        self.javascript_dir = os.path.join(self.install_dir, "assets", "javascript")
        self.template_dir = os.path.join(self.install_dir, "assets", "templates")
        self.css_dir = os.path.join(self.install_dir, "assets", "css")
        self.fonts_dir = os.path.join(self.install_dir, "assets", "fonts")
        self.webfonts_dir = os.path.join(self.install_dir, "assets", "webfonts")
        self.images_dir = os.path.join(self.install_dir, "assets", "images")

        # AUI
        self.aui_dir = os.path.join(self.install_dir, "assets", "aui")
        self.aui_css_dir = os.path.join(self.install_dir, "assets", "aui/css")
        self.aui_js_dir = os.path.join(self.install_dir, "assets", "aui/js")

        try:
            url = urlparse(str(self.http["url"]))
            net = url.netloc.split(":")
            self.host = net[0]
            try:
                self.port = net[1]
            except IndexError:
                self.port = 80

            if self.host == "":
                raise ValueError("Invalid host for 'url'")

            if self.managed_mode:
                from .http_auth import ManagedHTTPAuth

                if not self.AD.auth.runtime_available:
                    raise RuntimeError("Managed authorization is not initialized")
                self.managed_auth = ManagedHTTPAuth(
                    self.AD.auth,
                    allow_legacy_password=main_cfg.auth.allow_legacy_password,
                    public_static_paths=frozenset({"/javascript", "/fonts", "/webfonts", "/images", "/css"}),
                    trusted_proxies=main_cfg.http.trusted_proxies if main_cfg.http else [],
                )
                self.app = web.Application(middlewares=[self.managed_auth.middleware])
                self.app.router.add_get("/auth/login", self.managed_auth.login_page)
                self.app.router.add_get("/api/appdaemon/auth/csrf", self.managed_auth.csrf)
                self.app.router.add_post("/api/appdaemon/auth/login", self.managed_auth.login)
                self.app.router.add_post("/api/appdaemon/auth/logout", self.managed_auth.logout)
                self.app.router.add_get("/api/appdaemon/auth/me", self.managed_auth.identity)
            else:
                self.app = web.Application()
            self.app.middlewares.insert(0, self.runtime_admission)

            if "headers" in self.http:
                self.app.on_response_prepare.append(self.add_response_headers)

            # Setup event stream

            if self.managed_mode:
                from .stream.managed import ManagedADStream

                assert main_cfg.http is not None
                self.stream = ManagedADStream(
                    self.AD, self.app, self.transport, allow_legacy_password=main_cfg.auth.allow_legacy_password,
                    max_connections=main_cfg.http.managed_stream_max_connections,
                    handshake_timeout=main_cfg.http.managed_stream_handshake_timeout,
                    max_outbound_bytes=main_cfg.http.managed_stream_max_outbound_bytes,
                )
            else:
                self.stream = ADStream(self.AD, self.app, self.transport)
            self.executor = RuntimeExecutor(5, lambda: self.AD.require_runtime_work(cleanup=self.AD.in_shutdown_cleanup))

            if self.ssl_certificate is not None and self.ssl_key is not None:
                self.context = ssl.SSLContext(ssl.PROTOCOL_SSLv23)
                self.context.load_cert_chain(self.ssl_certificate, self.ssl_key)
            else:
                self.context = None

            self.setup_http_routes()

            #
            # API
            #

            if self.api is not None:
                self.logger.info("Starting API")
                self.setup_api_routes()
            else:
                self.logger.info("API is disabled")

            #
            # Admin
            #

            if self.admin is not None:
                self.logger.info("Starting Admin Interface")

                self.stats_update = "realtime"
                self._process_arg("stats_update", self.admin)
                admin_args = self.admin

            if self.old_admin is not None:
                self.logger.info("Starting Old Admin Interface")

                self.stats_update = "realtime"
                self._process_arg("stats_update", self.old_admin)
                admin_args = self.old_admin

            if self.old_admin is not None or self.admin is not None:
                self.admin_obj = Admin(
                    self.config_dir,
                    self.logging,
                    self.AD,
                    javascript_dir=self.javascript_dir,
                    template_dir=self.template_dir,
                    css_dir=self.css_dir,
                    fonts_dir=self.fonts_dir,
                    webfonts_dir=self.webfonts_dir,
                    images_dir=self.images_dir,
                    transport=self.transport,
                    **admin_args,
                )

            if self.old_admin is None and self.admin is None:
                self.logger.info("Admin Interface is disabled")
            #
            # Dashboards
            #

            if self.dashboard is not None:
                self._process_dashboard(self.dashboard)

            else:
                self.logger.info("Dashboards Disabled")

            #
            # Finish up and start the server
            #

            # handler = self.app.make_handler()

            # f = loop.create_server(handler, "0.0.0.0", int(self.port), ssl=context)
            # loop.create_task(f)

            if self.dashboard_obj is not None:
                self.AD.create_task(self.update_rss())

        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in HTTP module")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            if self.managed_mode:
                raise

    @property
    def logging(self):
        return self.AD.logging

    @property
    def loop(self):
        return self.AD.loop

    @property
    def has_been_started(self) -> bool:
        return self.runner is not None

    def __enter__(self, *args, **kwargs) -> asyncio.Event:
        self.start_event = asyncio.Event()
        self._start_task = self.AD.create_task(self.start_server())
        self._start_task.add_done_callback(lambda t: self.start_event.set())
        return self.start_event

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.start_event.clear()
        if self.runner is not None:
            self.loop.run_until_complete(self.stop_server())
            # self.loop.create_task(self.stop_server())

    async def wait_started(self) -> None:
        await self.start_event.wait()
        if self._start_task is not None:
            await self._start_task

    def _process_dashboard(self, dashboard):
        self.logger.info("Starting Dashboards")

        self._process_arg("dashboard_dir", dashboard)

        self.compile_on_start = True
        self._process_arg("compile_on_start", dashboard)

        self.force_compile = False
        self._process_arg("force_compile", dashboard)

        self.profile_dashboard = False
        self._process_arg("profile_dashboard", dashboard)

        self.rss_feeds = None
        self._process_arg("rss_feeds", dashboard)

        self.fa4compatibility = False
        self._process_arg("fa4compatibility", dashboard)

        if "rss_feeds" in dashboard:
            self.rss_feeds = []
            for feed in dashboard["rss_feeds"]:
                if feed["target"].count(".") != 1:
                    self.logger.warning("Invalid RSS feed target: %s", feed["target"])
                else:
                    self.rss_feeds.append(feed)

        self.rss_update = None
        self._process_arg("rss_update", dashboard)

        self.rss_last_update = None

        # find dashboard dir

        if self.dashboard_dir is None:
            if self.config_dir is None:
                self.dashboard_dir = find_path("dashboards")
            else:
                self.dashboard_dir = os.path.join(self.config_dir, "dashboards")

        self.javascript_dir = os.path.join(self.install_dir, "assets", "javascript")
        self.template_dir = os.path.join(self.install_dir, "assets", "templates")
        self.css_dir = os.path.join(self.install_dir, "assets", "css")
        self.fonts_dir = os.path.join(self.install_dir, "assets", "fonts")
        self.webfonts_dir = os.path.join(self.install_dir, "assets", "webfonts")
        self.images_dir = os.path.join(self.install_dir, "assets", "images")

        #
        # Setup compile directories
        #
        if self.config_dir is None:
            self.compile_dir = find_path("compiled")
        else:
            self.compile_dir = os.path.join(self.config_dir, "compiled")

        self.dashboard_obj = Dashboard(
            self.config_dir,
            self.logging,
            dash_compile_on_start=self.compile_on_start,
            dash_force_compile=self.force_compile,
            profile_dashboard=self.profile_dashboard,
            dashboard_dir=self.dashboard_dir,
            fa4compatibility=self.fa4compatibility,
            transport=self.transport,
            javascript_dir=self.javascript_dir,
            template_dir=self.template_dir,
            css_dir=self.css_dir,
            fonts_dir=self.fonts_dir,
            webfonts_dir=self.webfonts_dir,
            images_dir=self.images_dir,
        )
        self.setup_dashboard_routes()

    def _process_http(self, http):
        self._process_arg("tokens", http)
        self._process_arg("work_factor", http)
        self._process_arg("ssl_certificate", http)
        self._process_arg("ssl_key", http)

        self._process_arg("url", http)
        if not self.url:
            self.logger.warning("'{arg}' is '{value}'. Please configure appdaemon.yaml".format(arg="url", value=self.url))
            exit(0)

        self._process_arg("transport", http)
        self.logger.info("Using '%s' for event stream", self.transport)

        self._process_arg("static_dirs", http)

    async def start_server(self) -> None:
        self.logger.debug("Starting webserver on %s:%s", self.host, self.port)
        self.runner = web.AppRunner(self.app, access_log=self.access, access_log_class=CredentialSafeAccessLogger)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.host, int(self.port), ssl_context=self.context)
        try:
            await self.site.start()
            self.logger.info("Running on port %s", self.port)
        except gaierror as exc:
            raise ade.HTTPHostError(int(self.port)) from exc
        except Exception as exc:
            raise ade.HTTPFailure(f"{self.host}:{self.port}") from exc

    async def stop_server(self) -> None:
        if self._start_task is not None and not self._start_task.done() and self._start_task is not asyncio.current_task():
            self._start_task.cancel()
            await asyncio.gather(self._start_task, return_exceptions=True)
        if self.site is not None:
            self.logger.debug("Stopping HTTP site")
            await self.site.stop()
            self.site = None
        if self.runner is not None:
            self.logger.debug("Cleaning up AppRunner")
            await self.runner.cleanup()
            self.runner = None
        self.logger.info("Stopped HTTP server gracefully")

    @web.middleware
    async def runtime_admission(self, request: web.Request, handler) -> web.StreamResponse:
        if self.AD.stopping and request.path not in {"/livez", "/readyz"}:
            raise web.HTTPServiceUnavailable(text="AppDaemon is shutting down")
        return await handler(request)

    async def add_response_headers(self, request, response):
        for header, value in self.http["headers"].items():
            response.headers[header] = value

    def _process_arg(self, arg, kwargs):
        if kwargs:
            if arg in kwargs:
                setattr(self, arg, kwargs[arg])

    async def forcelogon(self, request):
        if self.managed_auth is not None:
            return await self.managed_auth.login_page(request)
        response = await self.logon_page(request)
        return response

    async def logon_response(self, request):
        try:
            data = await request.post()
            password = data["password"]

            context = await self.AD.auth.authenticate_legacy_browser(password, source=request.remote)
            if context is not None:
                self.access.info("Successful logon from %s", request.host)
                cookie = await self.AD.auth.create_legacy_cookie(context)
                request[AUTH_CONTEXT_KEY] = context
                if self.old_admin is not None:
                    response = await self._admin_page(request)
                else:
                    response = await self._list_dash(request)

                # Set cookie to last for 1 year
                response.set_cookie("adcreds", cookie, max_age=31536000)

            else:
                self.access.warning("Unsuccessful logon from %s", request.host)
                response = await self.logon_page(request)

            return response
        except Exception as exc:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in logon_response(): %s", type(exc).__name__)
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Server error in logon_response()")

    # noinspection PyUnusedLocal
    @secure
    async def list_dash(self, request):
        return await self._list_dash(request)

    async def _list_dash(self, request):
        response = await run_in_executor(self, self.dashboard_obj.get_dashboard_list)
        return web.Response(text=response, content_type="text/html")

    @secure
    async def load_dash(self, request):
        name = request.match_info.get("name", "Anonymous")
        params = request.query
        skin = params.get("skin", "default")
        recompile = params.get("recompile", False)
        if recompile == "1":
            recompile = True

        # Dashboard name and skin are used to build filesystem paths, so reject
        # any value containing path separators or parent references (CWE-22).
        for value in (name, skin):
            if (
                not value
                or "/" in value
                or "\\" in value
                or ".." in value
                or os.path.splitdrive(value)[0]
                or (os.altsep is not None and os.altsep in value)
            ):
                return self.get_response(request, 400, "Invalid dashboard request")

        response = await run_in_executor(self, self.dashboard_obj.get_dashboard, name, skin, recompile)

        return web.Response(text=response, content_type="text/html")

    async def update_rss(self):
        # Grab RSS Feeds
        if self.rss_feeds is not None and self.rss_update is not None:
            while not self.AD.stopping:
                try:
                    if self.rss_last_update is None or (self.rss_last_update + self.rss_update) <= time.time():
                        self.rss_last_update = time.time()

                        for feed_data in self.rss_feeds:
                            feed = await run_in_executor(self, feedparser.parse, feed_data["feed"])
                            if "bozo_exception" in feed:
                                self.logger.warning(
                                    "Error in RSS feed %s: %s",
                                    feed_data["feed"],
                                    feed["bozo_exception"],
                                )
                            else:
                                new_state = {"feed": feed}

                                # RSS Feeds always live in the admin namespace
                                await self.AD.state.set_state("rss", "admin", feed_data["target"], state=new_state)

                    await self.AD.utility.sleep(1, timeout_ok=True)
                except Exception:
                    self.logger.error("-" * 60)
                    self.logger.error("Unexpected error in update_rss()")
                    self.logger.error("-" * 60)
                    self.logger.error(traceback.format_exc())
                    self.logger.error("-" * 60)

    #
    # REST API
    #

    @securedata
    async def get_ad(self, request):
        return web.json_response({"state": {"status": "active"}}, dumps=convert_json)

    @securedata
    async def get_extensions(self, request):
        manager = getattr(self.AD, "extensions", None)
        if manager is None:
            return web.json_response({"extensions": []}, dumps=convert_json)
        return web.json_response({"extensions": manager.public_registry()}, dumps=convert_json)

    @securedata
    async def get_entity(self, request):
        namespace = None
        entity_id = None
        try:
            entity_id = request.match_info.get("entity")
            namespace = request.match_info.get("namespace")

            self.logger.debug("get_state() called, ns=%s, entity=%s", namespace, entity_id)
            from appdaemon.stream.app_inspection import safe_legacy_app_identities
            from appdaemon.stream.state_security import external_state
            identities = await safe_legacy_app_identities(self.AD) if namespace == "admin" else {}
            state = external_state(self.AD.state.get_entity(namespace, entity_id), namespace, entity_id, identities)

            self.logger.debug("result = %s", state)

            return web.json_response({"state": state}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_entity()")
            self.logger.error("Namespace: %s, entity: %s", namespace, entity_id)
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_entity()")

    @securedata
    async def get_namespace(self, request):
        namespace = None
        try:
            namespace = request.match_info.get("namespace")

            self.logger.debug("get_namespace() called, ns=%s", namespace)
            from appdaemon.stream.app_inspection import safe_legacy_app_identities
            from appdaemon.stream.state_security import external_state
            identities = await safe_legacy_app_identities(self.AD) if namespace == "admin" else {}
            state = external_state(self.AD.state.get_entity(namespace), namespace, identities=identities)

            self.logger.debug("result = %s", state)

            if state is None:
                return self.get_response(request, 404, "Namespace Not Found")

            return web.json_response({"state": state}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_namespace()")
            self.logger.error("Namespace: %s", namespace)
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_namespace()")

    @securedata
    async def get_namespace_entities(self, request):
        namespace = None
        try:
            namespace = request.match_info.get("namespace")

            self.logger.debug("get_namespace_entities() called, ns=%s", namespace)
            state = self.AD.state.list_namespace_entities(namespace)

            self.logger.debug("result = %s", state)

            if state is None:
                return self.get_response(request, 404, "Namespace Not Found")

            return web.json_response({"state": state}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_namespace_entities()")
            self.logger.error("Namespace: %s", namespace)
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_namespace_entities()")

    @securedata
    async def get_namespaces(self, request):
        try:
            self.logger.debug("get_namespaces() called)")
            state = self.AD.state.list_namespaces()
            self.logger.debug("result = %s", state)

            return web.json_response({"state": state}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_namespaces()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_namespaces()")

    @securedata
    async def get_services(self, request):
        try:
            self.logger.debug("get_services() called)")
            state = self.AD.services.list_services()
            self.logger.debug("result = %s", state)

            return web.json_response({"state": state}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_services()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_services()")

    @securedata
    async def get_state(self, request):
        try:
            self.logger.debug("get_state() called")
            from appdaemon.stream.app_inspection import safe_legacy_app_identities
            from appdaemon.stream.state_security import external_state
            state = external_state(self.AD.state.get_entity(), identities=await safe_legacy_app_identities(self.AD))

            if state is None:
                self.get_response(request, 404, "State Not Found")

            self.logger.debug("result = %s", state)

            return web.json_response({"state": state}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_state()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_state()")

    @securedata
    async def get_logs(self, request):
        try:
            self.logger.debug("get_logs() called")

            logs = await self.AD.logging.get_admin_logs()

            return web.json_response({"logs": logs}, dumps=convert_json)
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in get_logs()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return self.get_response(request, 500, "Unexpected error in get_logs()")

    # noinspection PyUnusedLocal
    @securedata
    async def call_service(self, request):
        try:
            try:
                data = await request.json()
            except json.decoder.JSONDecodeError:
                return self.get_response(request, 400, "JSON Decode Error")

            args = {}
            namespace = request.match_info.get("namespace")
            domain = request.match_info.get("domain")
            service = request.match_info.get("service")
            #
            # Some value munging for dashboard
            #
            for key in data:
                if key == "service":
                    pass
                elif key == "rgb_color":
                    m = re.search(r"\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", data[key])
                    if m:
                        r = m.group(1)
                        g = m.group(2)
                        b = m.group(3)
                        args["rgb_color"] = [r, g, b]
                elif key == "xy_color":
                    m = re.search(r"\s*(\d+\.\d+)\s*,\s*(\d+\.\d+)", data[key])
                    if m:
                        x = m.group(1)
                        y = m.group(2)
                        args["xy_color"] = [x, y]
                elif key == "json_args":
                    json_args = json.loads(data[key])
                    for k in json_args.keys():
                        args[k] = json_args[k]
                else:
                    args[key] = data[key]

            self.logger.debug("call_service() args = %s", args)

            context = request.get(AUTH_CONTEXT_KEY)
            if context is not None and not context.method.startswith("legacy."):
                res = await self.AD.services.call_service_external(
                    context, namespace, domain, service, args,
                    source=request_security(request).client if request.get(MANAGED_AUTH_KEY, False) is True else request.remote,
                )
            else:
                res = await self.AD.services.call_service(
                    namespace=namespace, domain=domain, service=service, data=args
                )
            return web.json_response({"response": res}, status=200, dumps=convert_json)

        except (AuthenticationRequired, AuthorizationDenied, SQLAlchemyError):
            raise
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in call_service()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return web.Response(status=500)

    @securedata
    async def fire_event(self, request):
        try:
            try:
                data = await request.json()
            except json.decoder.JSONDecodeError:
                return self.get_response(request, 400, "JSON Decode Error")

            args = {}
            namespace = request.match_info.get("namespace")
            event = request.match_info.get("event")
            #
            # Some value munging for dashboard
            #
            for key in data:
                if key == "event":
                    pass

                else:
                    args[key] = data[key]

            self.logger.debug("fire_event() args = %s", args)

            await self.AD.events.fire_event(namespace, event, **args)

            return web.Response(status=200)

        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in fire_event()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            return web.Response(status=500)

    # noinspection PyUnusedLocal
    @external_authorization_handled
    async def not_found(self, request):
        return self.get_response(request, 404, "Not Found")

    # Stream Handling

    async def stream_update(self, namespace, data, *, producer=None):
        if self.AD.stopping:
            self.logger.debug("Discarding stream update during runtime shutdown")
            return
        # self.logger.debug("stream_update() %s:%s", namespace, data)
        data["namespace"] = namespace
        if producer is None:
            self.AD.thread_async.call_async_no_wait(self.stream.process_event, data)
        else:
            self.AD.thread_async.call_async_no_wait(self.stream.process_event, data, producer)

    # Routes, Status and Templates

    def setup_api_routes(self):
        self.app.router.add_post("/api/appdaemon/service/{namespace}/{domain}/{service}", self.call_service)
        self.app.router.add_post("/api/appdaemon/event/{namespace}/{event}", self.fire_event)
        self.app.router.add_get("/api/appdaemon/service/", self.get_services)
        self.app.router.add_get("/api/appdaemon/state/{namespace}/{entity}", self.get_entity)
        self.app.router.add_get("/api/appdaemon/state/{namespace}", self.get_namespace)
        self.app.router.add_get("/api/appdaemon/state/{namespace}/", self.get_namespace_entities)
        self.app.router.add_get("/api/appdaemon/state/", self.get_namespaces)
        self.app.router.add_get("/api/appdaemon/state", self.get_state)
        self.app.router.add_get("/api/appdaemon/logs", self.get_logs)
        self.app.router.add_get("/api/appdaemon/extensions", self.get_extensions)
        self.app.router.add_post("/api/appdaemon/{endpoint}", self.call_app_endpoint)
        self.app.router.add_get("/api/appdaemon/{endpoint}", self.call_app_endpoint)
        self.app.router.add_get("/api/appdaemon", self.get_ad)

    def setup_http_routes(self):
        # Registered before any catch-all like the dashboards' /{name}: aiohttp < 3.10 matches in registration order
        self.app.router.add_get("/livez", self.livez)
        self.app.router.add_get("/readyz", self.readyz)
        self.app.router.add_get("/favicon.ico", self.not_found)
        self.app.router.add_get("/{gfx}.png", self.not_found)
        if not self.managed_mode:
            self.app.router.add_post("/logon_response", self.logon_response)

        # Add static path for JavaScript
        self.app.router.add_static("/javascript", self.javascript_dir)

        # Add static path for fonts
        self.app.router.add_static("/fonts", self.fonts_dir)

        # Add static path for webfonts
        self.app.router.add_static("/webfonts", self.webfonts_dir)

        # Add static path for images
        self.app.router.add_static("/images", self.images_dir)

        # Add static path for css
        self.app.router.add_static("/css", self.css_dir)
        if self.admin is not None:
            self.app.router.add_static("/aui", self.aui_dir)
            self.app.router.add_static("/aui/css", self.aui_css_dir)
            self.app.router.add_static("/aui/js", self.aui_js_dir)
            self.app.router.add_get("/", self.aui_page)
        elif self.old_admin is not None:
            self.app.router.add_get("/", self.admin_page)
        elif self.dashboard is not None:
            self.app.router.add_get("/", self.list_dash)
        else:
            self.app.router.add_get("/", self.error_page)

        # For App based Web Server
        self.app.router.add_get("/app/{route}", self.app_webserver)

        # Add static path for apps
        apps_static = self.AD.config_dir / "www"
        try:
            apps_static.mkdir(exist_ok=True)
        except OSError:
            self.logger.warning("Creation of the Web directory %s failed", apps_static)

        # Add router if necessary
        if apps_static.exists():
            self.app.router.add_static("/local", str(apps_static))

        # Setup user defined static paths
        for name, static_dir in self.static_dirs.items():
            if not os.path.isdir(static_dir):  # check if the folder exists
                self.logger.warning("The Web directory %s doesn't exist. So static route not set up", static_dir)

            else:
                self.app.router.add_static("/{}".format(name), static_dir)
                self.logger.debug("Successfully created the Web directory %s ", static_dir)

    def setup_dashboard_routes(self):
        self.app.router.add_get("/list", self.list_dash)
        self.app.router.add_get("/{name}", self.load_dash)

        # Setup Templates

        self.app.router.add_static("/compiled_javascript", self.dashboard_obj.compiled_javascript_dir)

        self.app.router.add_static("/compiled_css", self.dashboard_obj.compiled_css_dir)

        # Add path for custom_css if it exists

        custom_css = os.path.join(self.dashboard_obj.config_dir, "custom_css")
        if os.path.isdir(custom_css):
            self.app.router.add_static("/custom_css", custom_css)

        # Add path for custom_javascript if it exists

        custom_javascript = os.path.join(self.dashboard_obj.config_dir, "custom_javascript")
        if os.path.isdir(custom_javascript):
            self.app.router.add_static("/custom_javascript", custom_javascript)

    async def is_authorized(self, request, *, cookie_only: bool = False) -> bool:
        """Whether the request carries valid credentials, or no password is configured.

        A login cookie, if present, decides on its own. Otherwise the API's header or query password is accepted,
        unless ``cookie_only``.
        """
        if isinstance(request.get(AUTH_CONTEXT_KEY), AuthContext):
            return True
        if request.get(MANAGED_AUTH_KEY, False) is True:
            return False
        context = await self.AD.auth.authenticate_legacy_http(
            cookie=request.cookies.get("adcreds"),
            header=request.headers.get("x-ad-access"),
            query=request.query.get("api_password"),
            cookie_only=cookie_only,
            source=request.remote,
        )
        if context is not None:
            request[AUTH_CONTEXT_KEY] = context
        return context is not None

    async def _health_response(self, request, checks: health.Checks) -> web.Response:
        status = health.overall_status(checks)
        body: dict[str, Any] = {"status": status}
        if await self.is_authorized(request):
            try:
                await authorize(
                    self.AD.auth, request.get(AUTH_CONTEXT_KEY), ADMINISTRATOR,
                    operation="http.health_details",
                    source=request_security(request).client if request.get(MANAGED_AUTH_KEY, False) is True else request.remote,
                    audit=False, legacy_allowed=True,
                )
            except (AuthenticationRequired, AuthorizationDenied):
                pass
            except SQLAlchemyError as error:
                self.logger.error("Health authorization failed: %s", type(error).__name__)
            else:
                body["checks"] = checks
        return web.json_response(
            body,
            status=503 if status == "fail" else 200,
            content_type=health.CONTENT_TYPE,
            headers={"Cache-Control": "no-store"},
        )

    @external_authorization_handled
    async def livez(self, request):
        return await self._health_response(request, health.liveness_checks(self.AD))

    @external_authorization_handled
    async def readyz(self, request):
        return await self._health_response(request, health.readiness_checks(self.AD))

    # API

    async def terminate_app(self, name, objectid: str | None = None):
        for registry in (self.app_endpoints, self.app_routes):
            entries = registry.get(name)
            if not entries:
                continue
            if objectid is None:
                registry.pop(name, None)
                continue
            for handle, entry in tuple(entries.items()):
                if entry.get("objectid") == objectid:
                    entries.pop(handle)
            if not entries:
                registry.pop(name, None)

    def get_response(self, request, code, error):
        res = "<html><head><title>{} {}</title></head><body><h1>{} {}</h1>Error in API Call</body></html>".format(code, error, code, error)
        app = request.match_info.get("app", "system")
        if code == 200:
            self.access.info("API Call to %s: status: %s", app, code)
        else:
            self.access.warning("API Call to %s: status: %s, %s", app, code, error)
        return web.Response(body=res, status=code)

    def get_web_response(self, request, code, error):
        res = "<html><head><title>{} {}</title></head><body><h1>{} {}</h1>Error in Web Service Call</body></html>".format(code, error, code, error)
        app = request.match_info.get("app", "system")
        if code == 200:
            self.access.info("Web Call to %s: status: %s", app, code)
        else:
            self.access.warning("Web Call to %s: status: %s, %s", app, code, error)
        return web.Response(text=res, content_type="text/html")

    @securedata
    # @next-release get requests object in somehow
    async def call_app_endpoint(self, request):
        code = 200
        ret = ""
        endpoint = request.match_info.get("endpoint")

        try:
            ret, code = await self.dispatch_app_endpoint(endpoint, request)
        except (AuthenticationRequired, AuthorizationDenied, SQLAlchemyError):
            raise
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error during API call")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
            code = 500

        if code == 404:
            return self.get_response(request, code, "App Not Found")

        elif code == 500:
            return self.get_response(request, code, "An Error occurred while processing request")

        response = "OK"
        self.access.info("API Call to %s: status: %s %s", endpoint, code, response)

        return web.json_response(ret, status=code, dumps=convert_json)

    # Routes, Status and Templates

    async def register_endpoint(
        self,
        cb: Callable,
        endpoint: str,
        name: str,
        objectid: str | None = None,
        **kwargs: Optional[dict],
    ) -> str:
        if objectid is not None:
            objectid = self.AD.app_management.capture_app_generation(name, objectid)
        handle = uuid.uuid4().hex

        # first we check to ensure that endpoint not been used before
        for app_name in self.app_endpoints:
            for _, handle_data in self.app_endpoints[app_name].items():
                if handle_data["endpoint"] == endpoint:
                    # it exists already so don't let it pass
                    raise AttributeError(f"The given endpoint '{endpoint}' already exists and used by {app_name}")

        if name not in self.app_endpoints:
            self.app_endpoints[name] = {}

        self.app_endpoints[name][handle] = {
            "callback": cb,
            "endpoint": endpoint,
            "objectid": objectid,
            "kwargs": kwargs,
        }

        return handle

    async def deregister_endpoint(self, handle: str, name: str, objectid: str | None = None) -> None:
        if (
            name in self.app_endpoints
            and handle in self.app_endpoints[name]
            and (objectid is None or self.app_endpoints[name][handle].get("objectid") == objectid)
        ):
            del self.app_endpoints[name][handle]

    async def dispatch_app_endpoint(self, endpoint, request):
        callback = None
        rargs = {"request": request}
        policy = ADMINISTRATOR
        endpoint_record = None

        for name in self.app_endpoints:
            if callback is not None:  # a callback has been collected
                break

            for handle in self.app_endpoints[name]:
                app_endpoint = self.app_endpoints[name][handle]["endpoint"]

                if app_endpoint == endpoint:
                    callback = self.app_endpoints[name][handle]["callback"]
                    rargs.update(self.app_endpoints[name][handle]["kwargs"])
                    policy = self.app_endpoints[name][handle].get("external_policy", ADMINISTRATOR)
                    endpoint_record = self.app_endpoints[name][handle]
                    break

        if callback is not None:
            await _authorize_request(self, request, policy, "http.app_endpoint")
            use_dictionary_unpacking = has_expanded_kwargs(callback)

            if request.method == "POST":
                try:
                    args = await request.json() if request.can_read_body else None
                except json.decoder.JSONDecodeError:
                    return self.get_response(request, 400, "JSON Decode Error")
            else:
                args = request.query

            if self.app_endpoints.get(name, {}).get(handle) is not endpoint_record or endpoint_record.get("external_policy", ADMINISTRATOR) != policy:
                raise AuthorizationDenied
            if (
                endpoint_record.get("objectid") is not None
                and self.AD.app_management.get_app_instance(name, endpoint_record["objectid"]) is None
            ):
                return self.get_response(request, 404, "App Not Found")
            if asyncio.iscoroutinefunction(callback):
                if use_dictionary_unpacking is True:
                    return await callback(args, **rargs)
                else:
                    return await callback(args, rargs)
            else:
                if use_dictionary_unpacking is True:
                    return await run_in_executor(self, callback, args, **rargs)
                else:
                    return await run_in_executor(self, callback, args, rargs)
        else:
            return "", 404

    #
    # App based Web Server
    #
    async def register_route(
        self,
        cb: Callable,
        route: str,
        name: str,
        objectid: str | None = None,
        **kwargs: Optional[dict],
    ) -> str:
        if not asyncio.iscoroutinefunction(cb):  # must be async function
            self.logger.warning(
                ("Could not Register Callback for %s, using Route %s as Web Server Route. Callback must be Async"),
                name,
                route,
            )
            return

        if objectid is not None:
            objectid = self.AD.app_management.capture_app_generation(name, objectid)
        handle = uuid.uuid4().hex

        # first we check to ensure that route not been used before
        for app_name in self.app_routes:
            for _, handle_data in self.app_routes[app_name].items():
                if handle_data["route"] == route:
                    # it exists already so don't let it pass
                    raise AttributeError(f"The given route '{route}' already exists and used by {app_name}")

        if name not in self.app_routes:
            self.app_routes[name] = {}

        self.app_routes[name][handle] = {
            "callback": cb,
            "route": route,
            "objectid": objectid,
            "kwargs": kwargs,
        }

        return handle

    async def deregister_route(self, handle, name, objectid: str | None = None):
        if (
            name in self.app_routes
            and handle in self.app_routes[name]
            and (objectid is None or self.app_routes[name][handle].get("objectid") == objectid)
        ):
            del self.app_routes[name][handle]

    def set_external_endpoint_policy(
        self,
        name: str,
        handle: str,
        policy: Policy,
        *,
        route: bool = False,
        objectid: str | None = None,
    ) -> None:
        """Set an app endpoint or route's external authorization policy."""
        if not isinstance(policy, Policy):
            raise TypeError("Endpoint authorization policy must be a Policy")
        registry = self.app_routes if route else self.app_endpoints
        entry = registry[name][handle]
        if objectid is not None and entry.get("objectid") != objectid:
            raise RuntimeError("The HTTP handler is no longer owned by this application generation")
        registry[name][handle]["external_policy"] = policy

    def _is_public_app_handler(self, identifier: str | None, *, route: bool) -> bool:
        registry = self.app_routes if route else self.app_endpoints
        key = "route" if route else "endpoint"
        return any(
            item[key] == identifier and item.get("external_policy") == PUBLIC
            for handlers in registry.values()
            for item in handlers.values()
        )

    @route_secure
    async def app_webserver(self, request):
        name = None
        route = request.match_info.get("route")

        code = 404
        error = "Requested Server does not exist"

        callback = None
        rargs = {}
        policy = ADMINISTRATOR
        route_record = None

        for name in self.app_routes:
            if callback is not None:  # a callback has been collected
                break

            for handle in self.app_routes[name]:
                app_route = self.app_routes[name][handle]["route"]

                if app_route == route:
                    callback = self.app_routes[name][handle]["callback"]
                    rargs.update(self.app_routes[name][handle]["kwargs"])
                    policy = self.app_routes[name][handle].get("external_policy", ADMINISTRATOR)
                    route_record = self.app_routes[name][handle]
                    break

        if callback is not None:
            try:
                await _authorize_request(self, request, policy, "http.app_route")
                if self.app_routes.get(name, {}).get(handle) is not route_record or route_record.get("external_policy", ADMINISTRATOR) != policy:
                    raise AuthorizationDenied
                if (
                    route_record.get("objectid") is not None
                    and self.AD.app_management.get_app_instance(name, route_record["objectid"]) is None
                ):
                    return self.get_web_response(request, "404", "App Not Found")
            except AuthenticationRequired:
                return web.Response(status=401, text="Unauthorized")
            except AuthorizationDenied:
                return web.Response(status=403, text="Forbidden")
            except SQLAlchemyError as error:
                self.logger.error("HTTP authorization failed: %s", type(error).__name__)
                return web.Response(status=503, text="Authorization unavailable")
            self.access.debug("Web Call to %s for %s", route, name)

            try:
                task = self.AD.create_task(callback(request, rargs))
                self.AD.futures.add_future(name, task, route_record["objectid"])
                return await task
            except asyncio.CancelledError:
                code = 504
                error = "Request was Cancelled"

            except Exception:
                self.logger.error("-" * 60)
                self.logger.error("Unexpected error during Web call")
                self.logger.error("-" * 60)
                self.logger.error(traceback.format_exc())
                self.logger.error("-" * 60)
                code = 500
                error = "Request had an Error"

        return self.get_web_response(request, str(code), error)

    #
    # Admin
    #

    @external_authorization_handled
    async def aui_page(self, request):
        raise web.HTTPFound("/aui/index.html")

    @secure
    async def admin_page(self, request):
        return await self._admin_page(request)

    # Insecure version
    async def _admin_page(self, request):
        response = await self.admin_obj.admin_page(request.scheme, request.host)

        return web.Response(text=response, content_type="text/html")

    async def logon_page(self, request):
        response = await run_in_executor(self, self.generate_logon_page, request.scheme, request.host)
        return web.Response(text=response, content_type="text/html")

    @external_authorization_handled
    async def error_page(self, request):
        response = await run_in_executor(self, self.generate_error_page, request.scheme, request.host)
        return web.Response(text=response, content_type="text/html")

    def generate_logon_page(self, scheme, url):
        try:
            params = {}

            env = Environment(
                loader=FileSystemLoader(self.template_dir),
                autoescape=select_autoescape(["html", "xml"]),
            )

            template = env.get_template("logon.jinja2")
            rendered_template = template.render(params)

            return rendered_template

        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error creating logon page")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)

    def generate_error_page(self, scheme, url):
        try:
            params = {}

            env = Environment(
                loader=FileSystemLoader(self.template_dir),
                autoescape=select_autoescape(["html", "xml"]),
            )

            template = env.get_template("error.jinja2")
            rendered_template = template.render(params)

            return rendered_template

        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error creating logon page")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)
