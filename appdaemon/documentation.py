"""Public, read-only access to the documentation included in a wheel."""

from pathlib import Path
import re

from aiohttp import web


def setup_documentation_routes(app: web.Application, directory: Path) -> None:
    index = directory / "index.html"
    version_file = directory / "DOCUMENTATION_VERSION"
    try:
        version = version_file.read_text(encoding="utf-8").strip() if not version_file.is_symlink() else ""
    except (OSError, UnicodeError):
        version = ""
    available = directory.is_dir() and index.is_file() and not index.is_symlink() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*", version) is not None

    async def index_page(request: web.Request) -> web.StreamResponse:
        if not available:
            raise web.HTTPNotFound()
        return web.FileResponse(index)

    setattr(index_page, "__public_static_route__", True)
    app.router.add_get("/docs/", index_page)
    if available:
        app.router.add_static("/docs", directory, follow_symlinks=False)

        async def documentation_version(request: web.Request, response: web.StreamResponse) -> None:
            resource = getattr(request.match_info.route, "resource", None)
            if response.status == 200 and getattr(resource, "canonical", None) in {"/docs", "/docs/"}:
                response.headers["X-AppDaemon-Documentation-Version"] = version

        app.on_response_prepare.append(documentation_version)
    else:
        app.router.add_get("/docs/{path:.*}", index_page)
