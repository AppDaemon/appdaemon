from unittest.mock import Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from appdaemon.models.config.http import HTTPConfig
from appdaemon.request_security import RequestSecurityResolver
from multidict import CIMultiDict
from pydantic import ValidationError

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def request(peer, headers):
    transport = Mock()
    transport.get_extra_info.side_effect = lambda name, *args: (peer, 12345) if name == "peername" else None
    return make_mocked_request("GET", "/", headers=headers, transport=transport)


FORWARDED = {
    "Host": "internal:5050",
    "X-Forwarded-For": "203.0.113.24",
    "X-Forwarded-Proto": "https",
    "X-Forwarded-Host": "example.com",
    "X-Forwarded-Port": "443",
}


@pytest.mark.parametrize("network,peer", [("127.0.0.1", "127.0.0.1"), ("10.0.0.0/8", "10.1.2.3"), ("::1", "::1"), ("2001:db8::/32", "2001:db8::1")])
def test_trusted_proxy_resolves_properties(network, peer):
    info = RequestSecurityResolver([network]).resolve(request(peer, FORWARDED))
    assert (info.peer, info.client, info.origin, info.trusted_proxy) == (peer, "203.0.113.24", "https://example.com", True)


def test_untrusted_forwarding_is_ignored():
    info = RequestSecurityResolver(["10.0.0.0/8"]).resolve(request("127.0.0.1", FORWARDED))
    assert (info.client, info.origin, info.trusted_proxy) == ("127.0.0.1", "http://internal:5050", False)


def test_ipv6_external_origin_and_client():
    headers = {**FORWARDED, "X-Forwarded-For": "2001:db8::7", "X-Forwarded-Host": "[2001:db8::9]:8443", "X-Forwarded-Port": "8443"}
    info = RequestSecurityResolver(["::1"]).resolve(request("::1", headers))
    assert (info.client, info.hostname, info.port, info.origin) == ("2001:db8::7", "2001:db8::9", 8443, "https://[2001:db8::9]:8443")


@pytest.mark.parametrize(
    "field,value",
    [
        ("X-Forwarded-For", "203.0.113.1, 203.0.113.2"),
        ("X-Forwarded-For", "unknown"),
        ("X-Forwarded-Proto", "HTTPS"),
        ("X-Forwarded-Proto", "ftp"),
        ("X-Forwarded-Host", "user@example.com"),
        ("X-Forwarded-Host", "example.com:444"),
        ("X-Forwarded-Host", "[2001:db8::1"),
        ("X-Forwarded-Host", "example.com/path"),
        ("X-Forwarded-Port", "0"),
        ("X-Forwarded-Port", "65536"),
        ("X-Forwarded-Port", " 443"),
        ("X-Forwarded-Port", "443,443"),
        ("Forwarded", "for=203.0.113.24"),
    ],
)
def test_trusted_proxy_rejects_malformed_headers(field, value):
    with pytest.raises(web.HTTPBadRequest):
        RequestSecurityResolver(["127.0.0.1"]).resolve(request("127.0.0.1", {**FORWARDED, field: value}))


def test_trusted_proxy_rejects_missing_and_duplicate_headers():
    resolver = RequestSecurityResolver(["127.0.0.1"])
    missing = {key: value for key, value in FORWARDED.items() if key != "X-Forwarded-For"}
    duplicate = CIMultiDict(FORWARDED)
    duplicate.add("X-Forwarded-For", "203.0.113.25")
    for headers in (missing, duplicate):
        with pytest.raises(web.HTTPBadRequest):
            resolver.resolve(request("127.0.0.1", headers))


@pytest.mark.parametrize("network", ["", "invalid", "192.0.2.1/99", "2001:db8::/129", " 127.0.0.1"])
def test_invalid_proxy_configuration(network):
    with pytest.raises(ValidationError, match="Invalid trusted proxy"):
        HTTPConfig(trusted_proxies=[network])


@pytest.mark.parametrize(
    "values",
    [
        {"managed_stream_max_connections": 0},
        {"managed_stream_handshake_timeout": 0},
        {"managed_stream_handshake_timeout": float("inf")},
        {"managed_stream_max_outbound_bytes": -1},
    ],
)
def test_invalid_managed_stream_limits(values):
    with pytest.raises(ValidationError):
        HTTPConfig(**values)
