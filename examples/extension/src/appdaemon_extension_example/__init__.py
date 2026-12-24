"""Reference executable extension for the AppDaemon extension framework."""

from aiohttp import web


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

    async def start(self):
        return None

    async def stop(self):
        return None


extension = ExampleExtension()
