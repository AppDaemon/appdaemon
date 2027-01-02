import asyncio
import concurrent.futures
import hmac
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

import bcrypt
import feedparser
from aiohttp import web
from aiohttp.web_log import AccessLogger
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import exceptions as ade
from . import health
from .admin import Admin
from .dashboard import Dashboard
from .models.config import MainConfig
from .stream.adstream import ADStream
from .utils.file import find_path
from .utils.functools import convert_json, has_expanded_kwargs
from .utils.str import redact_credentials
from .utils.threading import run_in_executor

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


def securedata(myfunc):
    """
    Take care of streams and service calls
    """

    async def wrapper(*args):
        self = args[0]
        request = args[1]
        if await self.is_authorized(request):
            return await myfunc(*args)
        return self.get_response(request, "401", "Unauthorized")

    return wrapper


def secure(myfunc):
    """
    Take care of screen based security
    """

    async def wrapper(*args):
        self = args[0]
        request = args[1]
        if await self.is_authorized(request, cookie_only=True):
            return await myfunc(*args)
        return await self.forcelogon(request)

    return wrapper


class RedactingAccessLogger(AccessLogger):
    """Logs requests without the credentials in their URLs."""

    def _format_line(self, request, response, time):
        line = super()._format_line(request, response, time)
        return [(key, redact_credentials(value) if isinstance(value, str) else value) for key, value in line]


def route_secure(myfunc):
    """
    Take care of streams and service calls
    """

    async def wrapper(*args):
        self = args[0]
        request = args[1]
        if self.password is None or self.valid_tokens == []:
            return await myfunc(*args)
        elif "adcreds" in request.cookies:
            authorized = await self.is_authorized(request, cookie_only=True)
        else:
            authorized = request.query.get("token") in self.valid_tokens

        if authorized:
            return await myfunc(*args)
        return self.get_response(request, "401", "Unauthorized")

    return wrapper


class HTTP:
    """Handles serving the web UI"""

    AD: "AppDaemon"
    """Reference to the AppDaemon container object
    """
    name: str = "_http"
    executor: concurrent.futures.ThreadPoolExecutor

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

            self.app = web.Application()

            if "headers" in self.http:
                self.app.on_response_prepare.append(self.add_response_headers)

            # Setup event stream

            self.stream = ADStream(self.AD, self.app, self.transport)
            self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=5)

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
                self.loop.create_task(self.update_rss())

        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in HTTP module")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
            self.logger.error("-" * 60)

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
        start_task = self.AD.loop.create_task(self.start_server())
        start_task.add_done_callback(lambda t: self.start_event.set())
        return self.start_event

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.start_event.clear()
        if self.runner is not None:
            self.loop.run_until_complete(self.stop_server())
            # self.loop.create_task(self.stop_server())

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
        self.runner = web.AppRunner(self.app, access_log=self.access, access_log_class=RedactingAccessLogger)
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
        if self.site is not None:
            self.logger.debug("Stopping HTTP site")
            await self.site.stop()
        if self.runner is not None:
            self.logger.debug("Cleaning up AppRunner")
            await self.runner.cleanup()
        self.logger.info("Stopped HTTP server gracefully")

    async def add_response_headers(self, request, response):
        for header, value in self.http["headers"].items():
            response.headers[header] = value

    def _process_arg(self, arg, kwargs):
        if kwargs:
            if arg in kwargs:
                setattr(self, arg, kwargs[arg])

    @staticmethod
    def check_password(password, hash):
        return bcrypt.checkpw, str.encode(password), str.encode(hash)

    async def forcelogon(self, request):
        response = await self.logon_page(request)
        return response

    async def logon_response(self, request):
        try:
            data = await request.post()
            password = data["password"]

            if password == self.password:
                self.access.info("Successful logon from %s", request.host)
                hashed = bcrypt.hashpw(str.encode(self.password), bcrypt.gensalt(self.work_factor))
                if self.old_admin is not None:
                    response = await self._admin_page(request)
                else:
                    response = await self._list_dash(request)

                self.logger.debug("hashed=%s", hashed)
                # Set cookie to last for 1 year
                response.set_cookie("adcreds", hashed.decode("utf-8"), max_age=31536000)

            else:
                self.access.warning("Unsuccessful logon from %s", request.host)
                response = await self.logon_page(request)

            return response
        except Exception:
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error in logon_response()")
            self.logger.error("-" * 60)
            self.logger.error(traceback.format_exc())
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
    async def get_entity(self, request):
        namespace = None
        entity_id = None
        try:
            entity_id = request.match_info.get("entity")
            namespace = request.match_info.get("namespace")

            self.logger.debug("get_state() called, ns=%s, entity=%s", namespace, entity_id)
            state = self.AD.state.get_entity(namespace, entity_id)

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
            state = self.AD.state.get_entity(namespace)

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
            state = self.AD.state.get_entity()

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

            logs = await run_in_executor(self, self.AD.logging.get_admin_logs)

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

            res = await self.AD.services.call_service(
                namespace=namespace,
                domain=domain,
                service=service,
                data=args
            )  # fmt: skip
            return web.json_response({"response": res}, status=200, dumps=convert_json)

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
    async def not_found(self, request):
        return self.get_response(request, 404, "Not Found")

    # Stream Handling

    async def stream_update(self, namespace, data):
        # self.logger.debug("stream_update() %s:%s", namespace, data)
        data["namespace"] = namespace
        self.AD.thread_async.call_async_no_wait(self.stream.process_event, data)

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
        self.app.router.add_post("/api/appdaemon/{endpoint}", self.call_app_endpoint)
        self.app.router.add_get("/api/appdaemon/{endpoint}", self.call_app_endpoint)
        self.app.router.add_get("/api/appdaemon", self.get_ad)

    def setup_http_routes(self):
        # Registered before any catch-all like the dashboards' /{name}: aiohttp < 3.10 matches in registration order
        self.app.router.add_get("/livez", self.livez)
        self.app.router.add_get("/readyz", self.readyz)
        self.app.router.add_get("/favicon.ico", self.not_found)
        self.app.router.add_get("/{gfx}.png", self.not_found)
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

    def _secret_matches(self, supplied: str | None) -> bool:
        return supplied is not None and hmac.compare_digest(supplied.encode(), self.password.encode())

    async def is_authorized(self, request, *, cookie_only: bool = False) -> bool:
        """Whether the request carries valid credentials, or no password is configured.

        A login cookie, if present, decides on its own. Otherwise the API's header or query password is accepted,
        unless ``cookie_only``.
        """
        if self.password is None:
            return True
        if "adcreds" in request.cookies:
            cookie = request.cookies["adcreds"]
            # The cost is part of the hash, so an attacker-chosen one (up to 31) would tie up an executor thread
            if cookie[:4] not in ("$2a$", "$2b$", "$2y$") or cookie[4:6] != f"{int(self.work_factor):02d}":
                return False
            try:
                return await run_in_executor(self, bcrypt.checkpw, str.encode(self.password), str.encode(cookie))
            except ValueError:
                # Not a valid bcrypt hash
                return False
        if cookie_only:
            return False
        return self._secret_matches(request.headers.get("x-ad-access")) or self._secret_matches(request.query.get("api_password"))

    async def _health_response(self, request, checks: health.Checks) -> web.Response:
        status = health.overall_status(checks)
        body: dict[str, Any] = {"status": status}
        if await self.is_authorized(request):
            body["checks"] = checks
        return web.json_response(
            body,
            status=503 if status == "fail" else 200,
            content_type=health.CONTENT_TYPE,
            headers={"Cache-Control": "no-store"},
        )

    async def livez(self, request):
        return await self._health_response(request, health.liveness_checks(self.AD))

    async def readyz(self, request):
        return await self._health_response(request, health.readiness_checks(self.AD))

    # API

    async def terminate_app(self, name):
        if name in self.app_endpoints:
            del self.app_endpoints[name]

        if name in self.app_routes:
            del self.app_routes[name]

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

    async def register_endpoint(self, cb: Callable, endpoint: str, name: str, **kwargs: Optional[dict]) -> str:
        handle = uuid.uuid4().hex

        # first we check to ensure that endpoint not been used before
        for app_name in self.app_endpoints:
            for _, handle_data in self.app_endpoints[app_name].items():
                if handle_data["endpoint"] == endpoint:
                    # it exists already so don't let it pass
                    raise AttributeError(f"The given endpoint '{endpoint}' already exists and used by {app_name}")

        if name not in self.app_endpoints:
            self.app_endpoints[name] = {}

        self.app_endpoints[name][handle] = {"callback": cb, "endpoint": endpoint, "kwargs": kwargs}

        return handle

    async def deregister_endpoint(self, handle: str, name: str) -> None:
        if name in self.app_endpoints and handle in self.app_endpoints[name]:
            del self.app_endpoints[name][handle]

    async def dispatch_app_endpoint(self, endpoint, request):
        callback = None
        rargs = {"request": request}

        for name in self.app_endpoints:
            if callback is not None:  # a callback has been collected
                break

            for handle in self.app_endpoints[name]:
                app_endpoint = self.app_endpoints[name][handle]["endpoint"]

                if app_endpoint == endpoint:
                    callback = self.app_endpoints[name][handle]["callback"]
                    rargs.update(self.app_endpoints[name][handle]["kwargs"])
                    break

        if callback is not None:
            use_dictionary_unpacking = has_expanded_kwargs(callback)

            if request.method == "POST":
                try:
                    args = await request.json() if request.can_read_body else null
                except json.decoder.JSONDecodeError:
                    return self.get_response(request, 400, "JSON Decode Error")
            else:
                args = request.query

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
    async def register_route(self, cb: Callable, route: str, name: str, **kwargs: Optional[dict]) -> str:
        if not asyncio.iscoroutinefunction(cb):  # must be async function
            self.logger.warning(
                ("Could not Register Callback for %s, using Route %s as Web Server Route. Callback must be Async"),
                name,
                route,
            )
            return

        handle = uuid.uuid4().hex

        # first we check to ensure that route not been used before
        for app_name in self.app_routes:
            for _, handle_data in self.app_routes[app_name].items():
                if handle_data["route"] == route:
                    # it exists already so don't let it pass
                    raise AttributeError(f"The given route '{route}' already exists and used by {app_name}")

        if name not in self.app_routes:
            self.app_routes[name] = {}

        self.app_routes[name][handle] = {"callback": cb, "route": route, "kwargs": kwargs}

        return handle

    async def deregister_route(self, handle, name):
        if name in self.app_routes and handle in self.app_routes[name]:
            del self.app_routes[name][handle]

    @route_secure
    async def app_webserver(self, request):
        name = None
        route = request.match_info.get("route")

        code = 404
        error = "Requested Server does not exist"

        callback = None
        rargs = {}

        for name in self.app_routes:
            if callback is not None:  # a callback has been collected
                break

            for handle in self.app_routes[name]:
                app_route = self.app_routes[name][handle]["route"]

                if app_route == route:
                    callback = self.app_routes[name][handle]["callback"]
                    rargs.update(self.app_routes[name][handle]["kwargs"])
                    break

        if callback is not None:
            self.access.debug("Web Call to %s for %s", route, name)

            try:
                task = asyncio.create_task(callback(request, rargs))
                self.AD.futures.add_future(name, task)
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
