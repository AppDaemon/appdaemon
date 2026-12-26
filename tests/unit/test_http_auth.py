import asyncio
import json
import logging
import shutil
import ssl
import subprocess
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import appdaemon.auth as auth_module
import pytest
from aiohttp import TCPConnector, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from appdaemon.auth import AuthenticationError, AuthManager
from appdaemon.http_auth import CSRF_COOKIE, SESSION_COOKIE, ManagedHTTPAuth
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.storage import Storage
from sqlalchemy.exc import SQLAlchemyError

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


@asynccontextmanager
async def managed_app(tmp_path, *, config=None, legacy=False, logger=None):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=config, logger=logger)
    await auth.initialize()
    if legacy:
        auth.configure_legacy("legacy-secret", 4)
    http_auth = ManagedHTTPAuth(auth, allow_legacy_password=legacy)
    app = web.Application()
    app.router.add_get("/auth/login", http_auth.login_page)
    app.router.add_get("/api/appdaemon/auth/csrf", http_auth.csrf)
    app.router.add_post("/api/appdaemon/auth/login", http_auth.login)
    app.router.add_post("/api/appdaemon/auth/logout", http_auth.logout)
    app.router.add_get("/api/appdaemon/auth/me", http_auth.identity)

    async def protected(request):
        context = await http_auth.authenticate(request)
        if context is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        return web.json_response({"principal": context.principal})

    app.router.add_post("/isolated-operation", protected)
    try:
        async with TestClient(TestServer(app)) as client:
            yield auth, http_auth, client
    finally:
        await auth.dispose()
        await storage.dispose()


async def csrf(client):
    response = await client.get("/api/appdaemon/auth/csrf")
    token = (await response.json())["csrf_token"]
    return {"Origin": str(client.make_url("/")).rstrip("/"), "X-CSRF-Token": token}


async def login(client, username="user", password="a long test password", headers=None):
    headers = headers if headers is not None else await csrf(client)
    return await client.post("/api/appdaemon/auth/login", json={"username": username, "password": password}, headers=headers)


async def test_login_identity_logout_and_copied_cookie(tmp_path):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        headers = await csrf(client)
        response = await login(client, headers=headers)
        assert response.status == 200
        assert await response.json() == {"authenticated": True}
        cookie = response.cookies[SESSION_COOKIE]
        credential = cookie.value
        assert cookie["httponly"] and cookie["samesite"] == "Strict"
        assert not cookie["secure"] and cookie["path"] == "/"
        assert int(cookie["max-age"]) == 86400
        assert credential not in await response.text()
        response = await client.get("/api/appdaemon/auth/me")
        identity = await response.json()
        assert (identity["username"], identity["display_name"], identity["auth_method"]) == ("user", "User", "session")
        assert not identity["is_administrator"]
        assert credential not in json.dumps(identity)
        assert (await client.post("/isolated-operation", headers=headers)).status == 200
        response = await client.post("/api/appdaemon/auth/logout", headers=headers)
        assert response.status == 200
        assert response.cookies[SESSION_COOKIE]["max-age"] == "0"
        assert response.cookies[SESSION_COOKIE]["httponly"] and response.cookies[SESSION_COOKIE]["samesite"] == "Strict"
        assert not response.cookies[SESSION_COOKIE]["secure"]
        assert await auth.validate_session(credential) is None
        assert await auth.validate_access_token(token) is not None
        assert (await client.get("/api/appdaemon/auth/me", cookies={SESSION_COOKIE: credential})).status == 401
        assert (await client.post("/api/appdaemon/auth/logout", headers=headers)).status == 200


async def test_browser_form_and_https_cookie_attributes(tmp_path):
    async with managed_app(tmp_path) as (auth, handlers, client):
        await auth.create_user("user", "User", password="a long test password")
        page = await client.get("/auth/login")
        text = await page.text()
        assert 'name="username"' in text and 'name="csrf_token"' in text
        csrf_value = page.cookies[CSRF_COOKIE].value
        headers = {"Origin": str(client.make_url("/")).rstrip("/")}
        failed = await client.post(
            "/api/appdaemon/auth/login",
            data={"username": "user", "password": "wrong", "csrf_token": csrf_value},
            headers=headers,
        )
        assert failed.status == 401 and "Invalid username or password" in await failed.text()
        response = await client.post(
            "/api/appdaemon/auth/login",
            data={"username": "user", "password": "a long test password", "csrf_token": csrf_value},
            headers=headers,
            allow_redirects=False,
        )
        assert response.status == 303 and response.headers["Location"] == "/"
        response = await client.post(
            "/api/appdaemon/auth/logout",
            data={"csrf_token": csrf_value},
            headers=headers,
            allow_redirects=False,
        )
        assert response.status == 303 and response.headers["Location"] == "/auth/login"
        secure_response = await handlers.csrf(
            make_mocked_request("GET", "/", headers={"Host": "example.com"}, sslcontext=MagicMock())
        )
        assert secure_response.cookies[CSRF_COOKIE]["secure"]


@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL is needed for the isolated HTTPS server")
async def test_https_sets_secure_session_cookie(tmp_path):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    process = await asyncio.create_subprocess_exec(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key),
        "-out",
        str(cert),
        "-subj",
        "/CN=localhost",
        "-days",
        "1",
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert await process.wait() == 0
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    handlers = ManagedHTTPAuth(auth)
    app = web.Application()
    app.router.add_get("/api/appdaemon/auth/csrf", handlers.csrf)
    app.router.add_post("/api/appdaemon/auth/login", handlers.login)
    app.router.add_post("/api/appdaemon/auth/logout", handlers.logout)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server = TestServer(app)
    await server.start_server(ssl=tls)
    try:
        async with TestClient(server, connector=TCPConnector(ssl=False)) as client:
            headers = await csrf(client)
            response = await login(client, headers=headers)
            assert response.status == 200
            assert response.cookies[SESSION_COOKIE]["secure"]
            assert response.cookies[SESSION_COOKIE]["httponly"]
            response = await client.post("/api/appdaemon/auth/logout", headers=headers)
            assert response.status == 200
            assert response.cookies[SESSION_COOKIE]["max-age"] == "0"
            assert response.cookies[SESSION_COOKIE]["secure"] and response.cookies[SESSION_COOKIE]["httponly"]
            assert response.cookies[SESSION_COOKIE]["samesite"] == "Strict"
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.parametrize(
    "username,password",
    [
        ("user", "incorrect"),
        ("missing", "a long test password"),
        ("disabled", "a long test password"),
        ("passwordless", "a long test password"),
    ],
)
async def test_uniform_login_failure_and_dummy_verification(tmp_path, monkeypatch, username, password):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        await auth.create_user("disabled", "Disabled", password="a long test password", enabled=False)
        await auth.create_user("passwordless", "Passwordless")
        verify = AsyncMock(wraps=auth.verify_password)
        monkeypatch.setattr(auth, "verify_password", verify)
        response = await login(client, username, password)
        assert response.status == 401
        assert await response.json() == {"error": "Invalid credentials"}
        assert SESSION_COOKIE not in response.cookies
        verify.assert_awaited_once()


async def test_csrf_origin_and_malformed_requests(tmp_path):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        headers = await csrf(client)
        payload = {"username": "user", "password": "a long test password"}
        for bad_headers in (
            {},
            {"Origin": "https://evil.example", "X-CSRF-Token": headers["X-CSRF-Token"]},
            {"Origin": "null", "X-CSRF-Token": headers["X-CSRF-Token"]},
            {"Origin": headers["Origin"], "X-CSRF-Token": "invalid"},
        ):
            assert (await client.post("/api/appdaemon/auth/login", json=payload, headers=bad_headers)).status == 403
        assert (
            await client.post(
                "/api/appdaemon/auth/login",
                data="x" * 8193,
                headers={**headers, "Content-Type": "application/json"},
            )
        ).status == 400
        assert (
            await client.post(
                "/api/appdaemon/auth/login",
                data="[" * 1500 + "]" * 1500,
                headers={**headers, "Content-Type": "application/json"},
            )
        ).status == 400
        assert (await login(client, password="x" * 4097, headers=headers)).status == 400
        assert (await client.post("/api/appdaemon/auth/login", json={"username": 4}, headers=headers)).status == 400
        assert (await login(client, headers=headers)).status == 200
        assert (await client.post("/isolated-operation")).status == 403
        assert (await client.post("/api/appdaemon/auth/logout", headers={"Origin": "https://evil.example"})).status == 403
        assert (await client.post("/isolated-operation", headers=headers)).status == 200


async def test_same_origin_rejects_missing_hosts():
    request = make_mocked_request("POST", "/", headers={"Host": "", "Origin": "http://"})
    assert not ManagedHTTPAuth._same_origin(request)
    request = make_mocked_request("POST", "/", headers={"Host": "example.com", "Origin": "http://example.com:0"})
    assert not ManagedHTTPAuth._same_origin(request)


async def test_rate_limit_and_bounded_concurrency(tmp_path, monkeypatch):
    async with managed_app(tmp_path) as (auth, handlers, client):
        failed = AsyncMock(side_effect=AuthenticationError("invalid"))
        monkeypatch.setattr(auth, "login", failed)
        headers = await csrf(client)
        for _ in range(10):
            assert (await login(client, headers=headers)).status == 401
        assert (await login(client, headers=headers)).status == 429
        assert failed.await_count == 10
        handlers._limiter.attempts.clear()
        entered = asyncio.Event()
        release = asyncio.Event()
        count = 0

        async def blocked(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 4:
                entered.set()
            await release.wait()
            raise AuthenticationError("invalid")

        monkeypatch.setattr(auth, "login", blocked)
        tasks = [asyncio.create_task(login(client, f"user{i}", headers=headers)) for i in range(4)]
        await asyncio.wait_for(entered.wait(), 5)
        try:
            assert (await login(client, "fifth", headers=headers)).status == 429
        finally:
            release.set()
        assert all(response.status == 401 for response in await asyncio.gather(*tasks))
        assert handlers._limiter.inflight == 0


async def test_rate_limit_uses_peer_not_forwarded_headers(tmp_path, monkeypatch):
    async with managed_app(tmp_path) as (auth, _, client):
        monkeypatch.setattr(auth, "login", AsyncMock(side_effect=AuthenticationError("invalid")))
        headers = await csrf(client)
        for i in range(30):
            spoofed = {**headers, "X-Forwarded-For": f"192.0.2.{i}"}
            assert (await login(client, f"user{i}", headers=spoofed)).status == 401
        assert (await login(client, "next", headers={**headers, "X-Forwarded-For": "203.0.113.1"})).status == 429


async def test_rate_limit_audits_without_credentials(tmp_path, monkeypatch, caplog):
    logger = logging.getLogger("test-http-rate-audit")
    async with managed_app(tmp_path, logger=logger) as (auth, _, client):
        monkeypatch.setattr(auth, "login", AsyncMock(side_effect=AuthenticationError("invalid")))
        headers = await csrf(client)
        with caplog.at_level(logging.INFO, logger=logger.name):
            for _ in range(11):
                response = await login(client, password="private-password", headers=headers)
        assert response.status == 429
        assert "rate_limited" in caplog.text
        assert "private-password" not in caplog.text


async def test_bearer_context_precedence_and_no_legacy_downgrade(tmp_path):
    async with managed_app(tmp_path, legacy=True) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        _, token = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set())
        headers = await csrf(client)
        assert (await login(client, headers=headers)).status == 200
        session_cookie = client.session.cookie_jar.filter_cookies(client.make_url("/"))[SESSION_COOKIE].value
        assert (await client.get("/api/appdaemon/auth/me", headers={"Authorization": f"Bearer {token}"})).status == 200
        response = await client.get("/api/appdaemon/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert (await response.json())["auth_method"] == "access_token"
        for bad in ("Basic abc", "Bearer invalid", "Bearer ad_at_invalid", "Bearer " + token + " extra"):
            assert (await client.get("/api/appdaemon/auth/me", headers={"Authorization": bad, "x-ad-access": "legacy-secret"})).status == 401
        client.session.cookie_jar.clear()
        assert (await client.get("/api/appdaemon/auth/me", params={"api_password": session_cookie})).status == 401
        assert (await client.get("/api/appdaemon/auth/me", headers={"x-ad-access": "legacy-secret"})).status == 200
        assert (await client.get("/api/appdaemon/auth/me", headers={"x-ad-access": "legacy-secret"}, cookies={SESSION_COOKIE: "invalid"})).status == 401
        assert (await client.get("/api/appdaemon/auth/me", params={"api_password": token})).status == 401
        assert (await client.get("/api/appdaemon/auth/me", headers={"x-ad-access": token})).status == 401


async def test_storage_errors_fail_closed_without_leaking_details(tmp_path, monkeypatch, caplog):
    logger = logging.getLogger("test-http-storage-error")
    async with managed_app(tmp_path, legacy=True, logger=logger) as (auth, _, client):

        async def fail(*args, **kwargs):
            raise SQLAlchemyError("credential-and-hash-secret")

        monkeypatch.setattr(auth, "validate_access_token", fail)
        with caplog.at_level(logging.ERROR, logger=logger.name):
            response = await client.get(
                "/api/appdaemon/auth/me",
                headers={"Authorization": "Bearer ad_at_" + "a" * 43, "x-ad-access": "legacy-secret"},
            )
        assert response.status == 503
        assert "credential-and-hash-secret" not in await response.text()
        assert "credential-and-hash-secret" not in caplog.text
        assert "SQLAlchemyError" in caplog.text


async def test_login_storage_failure_does_not_issue_session_cookie(tmp_path, monkeypatch, caplog):
    async with managed_app(tmp_path) as (auth, _, client):
        async def fail(*args, **kwargs):
            raise SQLAlchemyError("sensitive database detail")

        monkeypatch.setattr(auth, "login", fail)
        response = await login(client)
        assert response.status == 503
        assert SESSION_COOKIE not in response.cookies
        assert "sensitive database detail" not in await response.text()
        assert "sensitive database detail" not in caplog.text


async def test_logout_storage_failure_reports_error_and_preserves_session(tmp_path, monkeypatch, caplog):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        headers = await csrf(client)
        response = await login(client, headers=headers)
        credential = response.cookies[SESSION_COOKIE].value

        async def fail(*args, **kwargs):
            raise SQLAlchemyError("sensitive database detail")

        monkeypatch.setattr(auth, "revoke_session_credential", fail)
        response = await client.post("/api/appdaemon/auth/logout", headers=headers)
        assert response.status == 503
        assert SESSION_COOKIE not in response.cookies
        assert await auth.validate_session(credential) is not None
        assert "sensitive database detail" not in await response.text()
        assert "sensitive database detail" not in caplog.text


@pytest.mark.parametrize("change", ["expired", "revoke", "disable", "delete"])
async def test_token_expiry_revocation_and_owner_status(tmp_path, change):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        expires = datetime.now(UTC) - timedelta(seconds=1) if change == "expired" else None
        token, credential = await auth.create_access_token((await auth.get_user("user"))["id"], "token", capabilities=set(), expires_at=expires)
        if change == "revoke":
            await auth.revoke_access_token(token.id)
        elif change == "disable":
            await auth.disable_user((await auth.get_user("user"))["id"])
        elif change == "delete":
            await auth.delete_user((await auth.get_user("user"))["id"])
        response = await client.get("/api/appdaemon/auth/me", headers={"Authorization": f"Bearer {credential}"})
        assert response.status == 401


async def test_legacy_cookie_precedence_and_explicit_configuration(tmp_path):
    async with managed_app(tmp_path, legacy=True) as (auth, _, client):
        legacy = await auth.authenticate_legacy_browser("legacy-secret")
        cookie = await auth.create_legacy_cookie(legacy)
        response = await client.get("/api/appdaemon/auth/me", cookies={"adcreds": cookie})
        assert (await response.json())["principal"] == "legacy.authenticated"
        assert (await client.get("/api/appdaemon/auth/me", cookies={"adcreds": "bad"}, headers={"x-ad-access": "legacy-secret"})).status == 401
    async with managed_app(tmp_path / "no-legacy") as (auth, _, client):
        with pytest.raises(ValueError, match="requires a configured password"):
            ManagedHTTPAuth(auth, allow_legacy_password=True)
        auth.configure_legacy("", 4)
        with pytest.raises(ValueError, match="requires a configured password"):
            ManagedHTTPAuth(auth, allow_legacy_password=True)
        assert (await client.get("/api/appdaemon/auth/me", headers={"x-ad-access": "legacy-secret"})).status == 401


async def test_administrator_token_is_restricted_and_bearer_needs_no_csrf(tmp_path):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.bootstrap_administrator("admin", "x" * 15)
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("admin"))["id"], (await auth.get_group("readers"))["id"])
        _, token = await auth.create_access_token((await auth.get_user("admin"))["id"], "restricted", capabilities={"state.read"})
        response = await client.get("/api/appdaemon/auth/me", headers={"Authorization": f"Bearer {token}"})
        identity = await response.json()
        assert identity["capabilities"] == ["state.read"]
        assert not identity["is_administrator"]
        assert (await client.post("/isolated-operation", headers={"Authorization": f"Bearer {token}", "Origin": "https://elsewhere.test"})).status == 200
        assert (await login(client, "admin", "x" * 15)).status == 200
        response = await client.get("/api/appdaemon/auth/me")
        assert (await response.json())["is_administrator"]


@pytest.mark.parametrize("change", ["disable", "delete", "password", "reset", "revoke"])
async def test_session_invalidated_on_account_or_session_change(tmp_path, change):
    async with managed_app(tmp_path) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        response = await login(client)
        credential = response.cookies[SESSION_COOKIE].value
        context = await auth.validate_session(credential)
        if change == "disable":
            await auth.disable_user((await auth.get_user("user"))["id"])
        elif change == "delete":
            await auth.delete_user((await auth.get_user("user"))["id"])
        elif change in ("password", "reset"):
            await auth.set_password((await auth.get_user("user"))["id"], "another long password", recovery=change == "reset")
        else:
            await auth.revoke_session(context.credential_id)
        assert (await client.get("/api/appdaemon/auth/me")).status == 401


async def test_absolute_expiry_and_infinite_cookie(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    config = AuthConfig(session_idle_timeout=0, session_max_lifetime=60)
    async with managed_app(tmp_path / "finite", config=config) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        response = await login(client)
        assert int(response.cookies[SESSION_COOKIE]["max-age"]) == 60
        now += timedelta(seconds=60)
        assert (await client.get("/api/appdaemon/auth/me")).status == 401
    config = AuthConfig(session_idle_timeout=0, session_max_lifetime=0)
    async with managed_app(tmp_path / "infinite", config=config) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        response = await login(client)
        assert not response.cookies[SESSION_COOKIE]["max-age"]
        now += timedelta(days=100)
        assert (await client.get("/api/appdaemon/auth/me")).status == 200


async def test_idle_expiry_and_session_survives_restart(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    config = AuthConfig(session_idle_timeout=60, session_max_lifetime=0)
    async with managed_app(tmp_path, config=config) as (auth, _, client):
        await auth.create_user("user", "User", password="a long test password")
        response = await login(client)
        credential = response.cookies[SESSION_COOKIE].value
    async with managed_app(tmp_path, config=config) as (_, _, client):
        now += timedelta(seconds=40)
        assert (await client.get("/api/appdaemon/auth/me", cookies={SESSION_COOKIE: credential})).status == 200
        now += timedelta(seconds=60)
        assert (await client.get("/api/appdaemon/auth/me", cookies={SESSION_COOKIE: credential})).status == 401


async def test_audit_and_responses_do_not_include_credentials(tmp_path, caplog):
    logger = logging.getLogger("test-http-auth-audit")
    with caplog.at_level(logging.INFO, logger=logger.name):
        async with managed_app(tmp_path, logger=logger) as (auth, _, client):
            await auth.create_user("user", "User", password="a long test password")
            headers = await csrf(client)
            failed = await login(client, password="private-bad-password", headers=headers)
            assert failed.status == 401
            assert "private-bad-password" not in await failed.text()
            response = await login(client, headers=headers)
            credential = response.cookies[SESSION_COOKIE].value
            await client.get("/api/appdaemon/auth/me", headers={"Authorization": "Bearer ad_at_private-token"})
            await client.post("/api/appdaemon/auth/logout", headers={"Origin": "https://evil.example"})
            await client.post("/api/appdaemon/auth/logout", headers=headers)
    assert "private-bad-password" not in caplog.text
    assert "ad_at_private-token" not in caplog.text
    assert credential not in caplog.text
    assert "auth.http.rejected" in caplog.text
    assert "auth.authentication.failed" in caplog.text
    assert "auth.authentication.succeeded" in caplog.text
    assert "auth.session.created" in caplog.text
    assert "auth.session.revoked" in caplog.text
