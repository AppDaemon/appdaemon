import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.auth import AuthManager
from appdaemon.documentation import setup_documentation_routes
from appdaemon.http import HTTP
from appdaemon.http_auth import ManagedHTTPAuth
from appdaemon.models.config import MainConfig
from yarl import URL

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("managed", [False, True])
async def test_public_documentation_and_traversal(tmp_path, managed):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.html").write_text("<html>local docs</html>")
    (docs / "DOCUMENTATION_VERSION").write_text("5.0.0\n")
    (docs / "page.css").write_text("body {}")
    (tmp_path / "secret").write_text("secret")
    (docs / "escape").symlink_to(tmp_path / "secret")
    middleware = [ManagedHTTPAuth(MagicMock(), public_static_paths=frozenset({"/docs"})).middleware] if managed else []
    app = web.Application(middlewares=middleware)
    setup_documentation_routes(app, docs)

    async def protected(request):
        return web.Response(text="private")

    app.router.add_get("/private", protected)
    app.router.add_get("/docs2", protected)
    async with TestClient(TestServer(app)) as client:
        for path in ("/docs/", "/docs/index.html"):
            for method in (client.get, client.head):
                response = await method(path)
                assert response.status == 200
                assert response.content_type == "text/html"
                assert response.headers["X-AppDaemon-Documentation-Version"] == "5.0.0"
        assert (await client.get("/docs/page.css")).status == 200
        assert (await client.get("/docs/missing")).status == 404
        assert (await client.get("/docs/escape")).status == 404
        assert (await client.get(URL("/docs/%2e%2e/secret", encoded=True))).status in (403, 404)
        assert (await client.post("/docs/index.html")).status == 405
        if managed:
            assert (await client.get("/private")).status == 401
            assert (await client.get("/docs2")).status == 401
            assert (await client.get("/docs/index.html", headers={"Authorization": "invalid"})).status == 200


async def test_absent_or_unversioned_documentation_is_not_advertised(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.html").write_text("unversioned")
    app = web.Application()
    setup_documentation_routes(app, docs)
    async with TestClient(TestServer(app)) as client:
        for path in ("/docs/", "/docs/index.html"):
            response = await client.get(path)
            assert response.status == 404
            assert "X-AppDaemon-Documentation-Version" not in response.headers


async def test_core_registers_documentation_without_admin_and_reserves_path(tmp_path):
    http = HTTP.__new__(HTTP)
    http.app = web.Application()
    http.install_dir = str(tmp_path)
    http.AD = MagicMock()
    http.AD.config_dir = tmp_path
    http.logger = MagicMock()
    http.managed_mode = False
    http.admin = http.old_admin = http.dashboard = None
    for name in ("javascript_dir", "fonts_dir", "webfonts_dir", "images_dir", "css_dir"):
        setattr(http, name, str(tmp_path))
    docs = tmp_path / "_docs"
    docs.mkdir()
    (docs / "index.html").write_text("<html>core</html>")
    (docs / "DOCUMENTATION_VERSION").write_text("5.0.0")
    (tmp_path / "secret").write_text("private")
    http.static_dirs = {"docs": str(tmp_path), "docs/nested": str(tmp_path)}
    http.setup_http_routes()
    async with TestClient(TestServer(http.app)) as client:
        assert (await client.get("/docs/index.html")).status == 200
        assert (await client.get("/docs/secret")).status == 404
    assert http.logger.warning.call_count == 2


async def test_api_only_http_has_documentation_without_admin(tmp_path, monkeypatch):
    docs = tmp_path / "_docs"
    docs.mkdir()
    (docs / "index.html").write_text("<html>core</html>")
    (docs / "DOCUMENTATION_VERSION").write_text("5.0.0")
    registered = []

    def setup(app, directory):
        registered.append(directory)
        setup_documentation_routes(app, docs)

    monkeypatch.setattr("appdaemon.http.setup_documentation_routes", setup)
    ad = MagicMock()
    ad.config_dir = tmp_path
    ad.stopping = False
    ad.run_in_executor = AsyncMock(side_effect=asyncio.to_thread)
    ad.auth = AuthManager(ad)
    config = MainConfig.model_validate(
        {
            "appdaemon": {
                "latitude": 0,
                "longitude": 0,
                "elevation": 0,
                "time_zone": "UTC",
                "config_dir": str(tmp_path),
                "config_file": "appdaemon.yaml",
            },
            "http": {"url": "http://127.0.0.1:5050"},
            "api": {},
        }
    )
    http = HTTP(ad, config)
    assert http.api is not None and http.admin is None and http.old_admin is None and http.dashboard is None
    assert registered == [Path(http.install_dir) / "_docs"]
    async with TestClient(TestServer(http.app)) as client:
        response = await client.get("/docs/index.html")
        assert response.status == 200
        assert response.headers["X-AppDaemon-Documentation-Version"] == "5.0.0"
