import ipaddress
import ssl
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator, model_validator

from .common import CoercedPath


class HTTPConfig(BaseModel, extra="allow"):
    url: HttpUrl | None = None
    password: SecretStr | None = None
    transport: Literal["ws", "socketio", "sockjs"] = "ws"
    ssl_enabled: bool | None = None
    ssl_certificate: CoercedPath | None = None
    ssl_key: CoercedPath | None = None
    static_dirs: dict[str, CoercedPath] | None = None
    headers: dict[str, str] | None = None
    trusted_proxies: list[str] = Field(default_factory=list)
    managed_stream_max_connections: int = Field(default=256, ge=1, strict=True)
    managed_stream_handshake_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)
    managed_stream_max_outbound_bytes: int = Field(default=16 * 1024 * 1024, ge=1, strict=True)

    @model_validator(mode="after")
    def validate_ssl_enabled(self) -> "HTTPConfig":
        if self.ssl_enabled is True and (self.ssl_certificate is None or self.ssl_key is None):
            raise ValueError("Incoming HTTPS requires both a server certificate and private key")
        return self

    @property
    def tls_enabled(self) -> bool:
        return self.ssl_enabled if self.ssl_enabled is not None else self.ssl_certificate is not None and self.ssl_key is not None

    def create_ssl_context(self) -> ssl.SSLContext | None:
        if not self.tls_enabled:
            return None
        context = ssl.SSLContext(ssl.PROTOCOL_SSLv23)
        context.load_cert_chain(
            self.ssl_certificate,
            self.ssl_key,
            password=(lambda: "") if self.ssl_enabled is True else None,
        )
        return context

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                ipaddress.ip_network(value, strict=False)
            except ValueError as error:
                raise ValueError(f"Invalid trusted proxy address or network: {value}") from error
        return values
