import ipaddress
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator

from .common import CoercedPath


class HTTPConfig(BaseModel, extra="allow"):
    url: HttpUrl | None = None
    password: SecretStr | None = None
    transport: Literal["ws", "socketio", "sockjs"] = "ws"
    ssl_certificate: CoercedPath | None = None
    ssl_key: CoercedPath | None = None
    static_dirs: dict[str, CoercedPath] | None = None
    headers: dict[str, str] | None = None
    trusted_proxies: list[str] = Field(default_factory=list)
    managed_stream_max_connections: int = Field(default=256, ge=1, strict=True)
    managed_stream_handshake_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)
    managed_stream_max_outbound_bytes: int = Field(default=16 * 1024 * 1024, ge=1, strict=True)

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                ipaddress.ip_network(value, strict=False)
            except ValueError as error:
                raise ValueError(f"Invalid trusted proxy address or network: {value}") from error
        return values
