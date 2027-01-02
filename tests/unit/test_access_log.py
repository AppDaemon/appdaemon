"""Tests for the log of requests to AppDaemon's HTTP server."""

import logging

import aiohttp
import pytest
from appdaemon.utils.str import redact_credentials

from .test_health import _make_ad, _make_http

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


@pytest.mark.asyncio
async def test_passwords_are_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    http = _make_http(_make_ad(), password="hunter2")
    http.access = logging.getLogger("test_access")
    http.host, http.port = "127.0.0.1", 0
    with caplog.at_level(logging.INFO, "test_access"):
        await http.start_server()
        try:
            _, port = http.runner.addresses[0][:2]
            url = f"http://127.0.0.1:{port}/readyz?api_password=hunter2&key=1"
            async with aiohttp.ClientSession() as session, session.get(url, headers={"Referer": url, "User-Agent": "test"}) as resp:
                assert "checks" in await resp.json(content_type=None)  # The password was accepted
        finally:
            await http.runner.cleanup()

    (record,) = (r for r in caplog.records if r.name == "test_access")
    assert "GET /readyz?api_password=REDACTED&key=1 HTTP/1.1" in record.message
    assert "hunter2" not in str(vars(record))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/x?api_password=a", "/x?api_password=REDACTED"),
        ("/x?a=1&token=b&c=2 HTTP/1.1", "/x?a=1&token=REDACTED&c=2 HTTP/1.1"),
        ('"/x?token=a#top"', '"/x?token=REDACTED#top"'),
        ("/x?token=", "/x?token=REDACTED"),
        ("/x?token=a'b\"c&d=1", "/x?token=REDACTED&d=1"),
        ("/x?api%5Fpassword=a", "/x?api%5Fpassword=REDACTED"),
        ("/x?my_token=keep", "/x?my_token=keep"),
        ("token=keep", "token=keep"),
    ],
)
def test_redact_credentials(text: str, expected: str) -> None:
    assert redact_credentials(text) == expected
