"""Reference executable extension for the AppDaemon extension framework."""

import json

from aiohttp import web
from appdaemon.authorization import capabilities


class ExampleExtension:
    async def initialize(self, context):
        async def status(request):
            return web.json_response(
                {
                    "extension": context.extension_id,
                    "version": context.extension_version,
                    "status": "active",
                }
            )

        context.register_http_endpoint(
            "GET",
            "/example/api/status",
            status,
            auth="none",
            name="extension_example_status",
        )

        async def configuration(request):
            path = context.storage_dir / "configuration.json"
            if request.method == "GET":
                data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"greeting": ""}
                return web.json_response(data)
            if request.content_type != "application/json":
                return web.json_response({"error": "Expected JSON"}, status=415)
            try:
                data = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                return web.json_response({"error": "Invalid JSON"}, status=400)
            if not isinstance(data, dict) or set(data) != {"greeting"} or not isinstance(data["greeting"], str) or len(data["greeting"]) > 80:
                return web.json_response({"error": "Invalid greeting"}, status=400)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            temporary.replace(path)
            return web.json_response(data)

        for method, capability in (("GET", "state.read"), ("POST", "state.write")):
            context.register_http_endpoint(
                method, "/example/api/configuration", configuration,
                auth="appdaemon", authorization=capabilities(capability),
            )

    async def start(self):
        return None

    async def stop(self):
        return None


extension = ExampleExtension()
