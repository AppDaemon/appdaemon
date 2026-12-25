"""Security properties for direct requests and a single trusted reverse proxy."""

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiohttp import web

_KEY = web.RequestKey("security_request", object) if hasattr(web, "RequestKey") else "security_request"
_HOSTNAME = re.compile(r"(?=.{1,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.?\Z")
_FORWARDED = ("X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host", "X-Forwarded-Port")


@dataclass(frozen=True)
class RequestSecurity:
    peer: str | None
    client: str | None
    scheme: str
    hostname: str
    port: int
    origin: str
    trusted_proxy: bool


def _authority(value: str, scheme: str) -> tuple[str, int, bool]:
    if not value or any(char.isspace() or ord(char) < 33 or ord(char) == 127 for char in value):
        raise ValueError("Invalid host")
    parsed = urlsplit(f"{scheme}://{value}")
    if parsed.netloc != value or parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Invalid host")
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError("Invalid host")
    if value.startswith("["):
        if "%" in hostname:
            raise ValueError("Scoped IPv6 addresses are unsupported")
        hostname = str(ipaddress.IPv6Address(hostname))
        if not re.fullmatch(r"\[[^]]+\](?::[0-9]+)?", value):
            raise ValueError("Invalid host")
    else:
        if not _HOSTNAME.fullmatch(hostname) or value.count(":") > 1:
            raise ValueError("Invalid host")
        if all(char in "0123456789." for char in hostname):
            ipaddress.IPv4Address(hostname)
    explicit_port = value.rsplit("]", 1)[-1].startswith(":") if value.startswith("[") else ":" in value
    if explicit_port and not value.rsplit(":", 1)[-1].isdigit():
        raise ValueError("Invalid port")
    port = parsed.port if explicit_port else (443 if scheme == "https" else 80)
    if port is None or not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    return hostname.lower(), port, explicit_port


class RequestSecurityResolver:
    def __init__(self, trusted_proxies: list[str] | tuple[str, ...] = ()) -> None:
        self.networks = tuple(ipaddress.ip_network(network, strict=False) for network in trusted_proxies)

    def resolve(self, request: web.Request) -> RequestSecurity:
        transport = request.transport
        peername = transport.get_extra_info("peername") if transport is not None else None
        peer = peername[0] if isinstance(peername, tuple) and isinstance(peername[0], str) else None
        try:
            peer_ip = ipaddress.ip_address(peer) if peer else None
        except ValueError:
            peer_ip = None
        trusted = peer_ip is not None and any(peer_ip in network for network in self.networks)
        scheme = request.scheme
        client = peer
        try:
            if trusted:
                if request.headers.getall("Forwarded", []):
                    raise ValueError("Unsupported Forwarded header")
                values = []
                for header in _FORWARDED:
                    found = request.headers.getall(header, [])
                    if len(found) != 1 or not found[0] or "," in found[0] or any(c.isspace() for c in found[0]):
                        raise ValueError(f"Invalid {header}")
                    values.append(found[0])
                if "%" in values[0]:
                    raise ValueError("Scoped IPv6 addresses are unsupported")
                client = str(ipaddress.ip_address(values[0]))
                scheme = values[1]
                if scheme not in ("http", "https"):
                    raise ValueError("Invalid forwarded scheme")
                host, host_port, explicit_port = _authority(values[2], scheme)
                if not values[3].isascii() or not values[3].isdigit():
                    raise ValueError("Invalid forwarded port")
                port = int(values[3])
                if not 1 <= port <= 65535 or (explicit_port and host_port != port):
                    raise ValueError("Conflicting forwarded port")
            else:
                if scheme not in ("http", "https") or len(request.headers.getall("Host", [])) != 1:
                    raise ValueError("Invalid direct request")
                host, port, _ = _authority(request.host, scheme)
            authority = f"[{host}]" if ":" in host else host
            default_port = 443 if scheme == "https" else 80
            origin = f"{scheme}://{authority}" + (f":{port}" if port != default_port else "")
            return RequestSecurity(peer, client, scheme, host, port, origin, bool(trusted))
        except (ValueError, OverflowError) as error:
            raise web.HTTPBadRequest(text="Invalid request security properties") from error


_DIRECT = RequestSecurityResolver()


def request_security(request: web.Request) -> RequestSecurity:
    info = request.get(_KEY)
    if info is None:
        info = _DIRECT.resolve(request)
        request[_KEY] = info
    return info


def set_request_security(request: web.Request, resolver: RequestSecurityResolver) -> RequestSecurity:
    info = resolver.resolve(request)
    request[_KEY] = info
    return info
