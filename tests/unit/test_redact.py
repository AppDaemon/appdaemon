"""Tests that passwords, tokens and login cookies don't reach the logs."""

import asyncio
import copy
import io
import json
import logging
import logging.config
import sys
from datetime import datetime
from pathlib import Path
from time import perf_counter
from urllib.parse import quote

import aiohttp
import pytest
from appdaemon.__main__ import PRE_LOGGING, parse_arguments, parse_config
from appdaemon.logging import AppNameFormatter, JSONFormatter
from appdaemon.models.config.http import HTTPConfig
from appdaemon.utils import redact as redact_module
from appdaemon.utils.redact import hide_secrets_of, redact
from pydantic import SecretBytes, ValidationError

from .test_health import _cookie, _make_ad, _make_http

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]

COOKIE = "$2b$04$" + "a" * 53
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJhYmMifQ.c2lnbmF0dXJl"


@pytest.fixture(autouse=True)
def no_known_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redact_module, "_known", None)


def _is_hidden(text: str, secret: str) -> bool:
    result = redact(text)
    forms = (secret, json.dumps(secret)[1:-1], repr(secret)[1:-1], repr(secret.encode())[2:-1])
    return "REDACTED" in result and not any(form in result for form in forms)


@pytest.mark.parametrize("secret", ["hunter2", "a'b", 'a"b', "a\\b", "a b,c}d", "päss"])
@pytest.mark.parametrize("name", ["password", "db_password", "accessToken", "api_key", "x-ad-access", "PIN_CODE"])
def test_labeled_secrets_are_hidden(name: str, secret: str) -> None:
    data = {"before": 1, name: secret, "after": 2}
    for text in (repr(data), json.dumps(data), json.dumps({"payload": json.dumps(data)}), repr({name: secret.encode()})):
        assert _is_hidden(text, secret), redact(text)
    assert "after" in redact(repr(data))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("GET /x?api_password=a&b=1 HTTP/1.1", "GET /x?api_password=REDACTED&b=1 HTTP/1.1"),
        ("/x?token=a'b\"c&d=1", "/x?token=REDACTED&d=1"),
        ("/x?api%5Fpassword=a&b%20c=1", "/x?api%5Fpassword=REDACTED&b%20c=1"),
        ("/x?next=/y?token=a", "/x?next=/y?token=REDACTED"),
        ("/x?next=/y?tok%65n=a", "/x?next=/y?tok%65n=REDACTED"),
        ("/x?next=%2Fy%3Ftoken%3Da%26b%3D1&c=2", "/x?next=%2Fy%3Ftoken%3DREDACTED%26b%3D1&c=2"),
        ("/x?token=a?b", "/x?token=REDACTED"),
        ("/x?%1b%00%0atoken=a", "/x?%1b%00%0atoken=REDACTED"),
        ("'token': ['a', 'b'], 'c': 1", "'token': REDACTED, 'c': 1"),
        ("https://weather/?q=Paris&appid=a", "https://weather/?q=Paris&appid=REDACTED"),
        ("mqtt://me:p@ss@host:1883", "mqtt://me:REDACTED@host:1883"),
        ("password=a next", "password=REDACTED next"),
        ("Authorization: Bearer abc", "Authorization: REDACTED"),
        ("sent Bearer abcdefgh", "sent Bearer REDACTED"),
        (f"cookie is {COOKIE}.", "cookie is REDACTED."),
        (f"using {JWT}", "using REDACTED"),
    ],
)
def test_secrets_in_text_are_hidden(text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "KeyError: 'sensor'",
        "TokenError: expected a name",
        "the password is wrong",
        "alarm bypass: on, status code: 404, pin: True, max_tokens: 5",
        "password:\n  next line",
        '{"url":"http://h:8123","email":"a@b.com"}',
        "http://host:8123/a@b?entity_id=light.token",
        "{'entity_id': 'light.kitchen', 'brightness': 255}",
    ],
)
def test_ordinary_messages_are_kept(text: str) -> None:
    assert redact(text) == text


def test_configured_secrets_are_hidden_everywhere() -> None:
    http = HTTPConfig(url="http://127.0.0.1:5050", password="it's a \"secret\"/é")
    hide_secrets_of({"http": http, "plugins": [{"x": SecretBytes(b"mqtt-password")}, {"short": SecretBytes(b"light")}]})
    password = http.password.get_secret_value()
    for form in (password, json.dumps(password), repr([password]), aiohttp.client.URL("http://h/").with_query(x=password)):
        assert "secret" not in redact(f"Sent {form}")
    assert redact("Sent mqtt-password to light.kitchen") == "Sent REDACTED to light.kitchen"


CONFIG = """
appdaemon:
  latitude: 0
  longitude: 0
  elevation: 0
  time_zone: UTC
  secrets: /conf/my-secrets.yaml
  plugins:
    HASS:
      type: hass
http:
  url: http://127.0.0.1:5050
  password: {password}
  tokens: [stream-token-1, stream-token-2]
  headers:
    X-Api-Key: header-secret
"""
SECRETS = ("stream-token-1", "stream-token-2", "header-secret")


@pytest.fixture
def startup_log():
    """The log for everything that isn't one of AppDaemon's own loggers, such as libraries."""
    config = copy.deepcopy(PRE_LOGGING)
    log = config["handlers"]["stdout"]["stream"] = io.StringIO()
    config["root"]["level"] = "DEBUG"
    root = logging.getLogger()
    before = root.level, root.handlers[:]
    logging.config.dictConfig(config)
    yield log
    root.setLevel(before[0])
    root.handlers[:] = before[1]


@pytest.mark.parametrize("password", ["correct horse", "12345678"])
def test_configured_secrets_are_hidden_from_startup(
    tmp_path: Path, startup_log: io.StringIO, monkeypatch: pytest.MonkeyPatch, password: str
) -> None:
    (tmp_path / "appdaemon.yaml").write_text(CONFIG.format(password=password))
    monkeypatch.setattr(sys, "argv", ["appdaemon", "-c", str(tmp_path), "-D", "DEBUG"])
    secrets = (password, *SECRETS)
    library = logging.getLogger("some.library")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token-from-the-add-on")
    try:
        parse_config(parse_arguments())
        secrets += ("token-from-the-add-on",)
    except ValidationError as e:  # It's read as a number, and the error includes it
        assert "12345678" in str(e)
        library.error(str(e))
    library.warning("Sent %s with token=hunter2 and /conf/my-secrets.yaml", secrets)
    log = startup_log.getvalue()
    assert "token=REDACTED and /conf/my-secrets.yaml" in log
    assert not any(secret in log for secret in secrets)


@pytest.mark.parametrize(
    "text",
    ["token=[" * 15_000, "%5c" * 30_000, "token=" + "\\" * 50_000 + '"' + "\\" * 50_000, "-eyJaaaaa" * 10_000, "\\" * 50_000, "&%41=" * 20_000, "password='" * 10_000, "a://" * 20_000, "a" * 100_000, '"' * 100_000],
    ids=lambda text: text[:10],
)
def test_long_messages_are_fast(text: str) -> None:
    hide_secrets_of([SecretBytes(rb"!secret-long"), SecretBytes("é-secret-long".encode()), SecretBytes(rb"ab\\\\\cdefgh"), SecretBytes(rb"\\\secret")])
    start = perf_counter()
    redact(text)
    assert perf_counter() - start < 1


class Logs:
    """Everything logged at every level, as AppDaemon writes it and without hiding anything."""

    def __init__(self) -> None:
        self.logger = logging.getLogger("test_redact")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        formatters = (AppNameFormatter("{message}", style="{"), JSONFormatter(now=datetime.now), logging.Formatter())
        self.handlers = [logging.StreamHandler(io.StringIO()) for _ in formatters]
        # The unprotected one is last, because formatters share the text of exceptions
        for handler, formatter in zip(self.handlers, formatters, strict=True):
            handler.setFormatter(formatter)
            self.logger.addHandler(handler)

    def read(self) -> tuple[str, str, str]:
        return tuple(handler.stream.getvalue() for handler in self.handlers)


@pytest.fixture
def logs():
    logs = Logs()
    yield logs
    logs.logger.handlers.clear()


def test_exceptions_are_covered(logs: Logs) -> None:
    logs.logger.handlers.reverse()  # Formatters share the text of exceptions, and the first one here doesn't hide anything
    try:
        raise ValueError("password=hunter2")
    except ValueError:
        logs.logger.exception("token=%s", "hunter2")
    for log in logs.read()[:2]:
        assert "ValueError: password=REDACTED" in log
        assert "token=REDACTED" in log


def test_stacks_are_covered() -> None:
    assert AppNameFormatter("{message}", style="{").formatStack("password=hunter2") == "password=REDACTED"


async def _talk(ws: aiohttp.ClientWebSocketResponse, transport: str, message: dict) -> str:
    text = json.dumps(message)
    if transport == "socketio":
        await ws.receive_str()
        await ws.send_str("40/stream,")
        await ws.receive_str()
        text = "42/stream," + json.dumps(["down", text])
    await ws.send_str(text)
    return await ws.receive_str()


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", ["hunter2", "fred'sdog", 'say "hi" & bye'])
@pytest.mark.parametrize("transport", ["ws", "socketio"])
async def test_no_way_of_logging_in_leaks_the_password(logs: Logs, transport: str, secret: str) -> None:
    ad = _make_ad()
    ad.logging.get_child.return_value = ad.logging.get_access.return_value = logs.logger

    async def process_event(*args) -> None: ...

    ad.events.process_event = process_event
    ad.loop, ad.executor = asyncio.get_running_loop(), None
    http = _make_http(ad, password=secret, transport=transport)
    http.host, http.port = "127.0.0.1", 0
    path = "/stream" if transport == "ws" else "/socket.io/?EIO=4&transport=websocket"
    cookie = _cookie(secret)
    credentials = {"params": {"api_password": secret}}, {"headers": {"x-ad-access": secret}}, {"cookies": {"adcreds": cookie}}

    await http.start_server()
    try:
        url = f"http://127.0.0.1:{http.runner.addresses[0][1]}"
        async with asyncio.timeout(20), aiohttp.ClientSession(url) as session:
            for given in credentials:
                async with session.get("/readyz", **given) as resp:
                    assert "checks" in await resp.text()
            for password in (secret, secret + "wrong"):
                await (await session.post("/logon_response", data={"password": password})).read()
            session.cookie_jar.clear()
            # The web server logs requests that it can't read on its own
            reader, writer = await asyncio.open_connection("127.0.0.1", http.runner.addresses[0][1])
            writer.write(f"GET /readyz?token={quote(secret)} HTTP/broken\r\n\r\n".encode())
            assert b"400" in await reader.readline()
            writer.close()
            for data in ({"password": secret}, {"cookie": cookie}, {"password": secret + "wrong"}):
                hello = {"request_type": "hello", "request_id": "1", "data": {"client_name": "test"} | data}
                # The ways to log in are also sent when connecting, as browsers do with cookies
                async with session.ws_connect(path, headers={"x-ad-access": secret, "Cookie": f"adcreds={cookie}"}) as ws:
                    reply = await _talk(ws, transport, hello)
                    assert ("authorization failed" in reply) is (secret + "wrong" in data.values())
    finally:
        await http.runner.cleanup()

    *written, unprotected = logs.read()
    forms = {secret, json.dumps(secret)[1:-1], repr(secret)[1:-1], cookie}
    assert cookie in unprotected  # It would be logged if it weren't hidden
    assert any(form in unprotected for form in forms - {cookie})
    for log in written:
        assert "HTTP/broken" in log
        assert [line for line in log.splitlines() if any(form in line for form in forms)] == []
