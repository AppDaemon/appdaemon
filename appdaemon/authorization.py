"""Server-side authorization policies for external operations."""

from dataclasses import dataclass
from enum import Enum
from typing import TypeVar

from .auth import AuthContext, AuthManager


class Access(Enum):
    PUBLIC = "public"
    AUTHENTICATED = "authenticated"
    INTERACTIVE = "interactive"
    CAPABILITIES = "capabilities"
    ADMINISTRATOR = "administrator"


@dataclass(frozen=True)
class Policy:
    access: Access
    capabilities: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if (self.access is Access.CAPABILITIES) != bool(self.capabilities):
            raise ValueError("Capability policies require a nonempty capability set")


PUBLIC = Policy(Access.PUBLIC)
AUTHENTICATED = Policy(Access.AUTHENTICATED)
INTERACTIVE = Policy(Access.INTERACTIVE)
ADMINISTRATOR = Policy(Access.ADMINISTRATOR)


def capabilities(*names: str) -> Policy:
    if not all(isinstance(name, str) and name for name in names):
        raise ValueError("Capability names must be nonempty strings")
    return Policy(Access.CAPABILITIES, frozenset(names))


STATE_READ = capabilities("state.read")
STATE_WRITE = capabilities("state.write")
EVENT_LISTEN = capabilities("event.listen")
EVENT_FIRE = capabilities("event.fire")
LOGS_READ = capabilities("logs.read")
SERVICE_CALL = capabilities("service.call")
SCHEDULER_INVOKE = capabilities("scheduler.invoke")
CALLBACK_INVOKE = capabilities("callback.invoke")

ADMINISTRATIVE_EVENTS = frozenset(
    {
        "app_created",
        "app_edited",
        "app_initialized",
        "app_removed",
        "app_terminated",
        "appd_started",
        "appd_stopped",
        "call_service",
        "component_loaded",
        "entity_registry_updated",
        "homeassistant_started",
        "plugin_started",
        "plugin_stopped",
        "service_deregistered",
        "service_registered",
        "stream_connected",
        "stream_disconnected",
    }
)


def is_administrative_event(namespace: str, event: str) -> bool:
    return namespace == "admin" or event.startswith("__AD_") or event in ADMINISTRATIVE_EVENTS


_Handler = TypeVar("_Handler")


def external_authorization_handled(handler: _Handler) -> _Handler:
    """Mark a trusted route as applying its own external authorization."""
    setattr(handler, "__external_authorization_handled__", True)
    return handler


class AuthorizationDenied(Exception):
    """An authenticated principal is not permitted to perform an operation."""


class AuthenticationRequired(Exception):
    """An operation requires a currently valid authentication context."""


def _permitted(context: AuthContext, policy: Policy, administrator: bool) -> bool:
    if policy.access is Access.AUTHENTICATED:
        return True
    if policy.access is Access.INTERACTIVE:
        return context.method == "session"
    if policy.access is Access.CAPABILITIES:
        return policy.capabilities <= context.effective_capabilities
    if policy.access is Access.ADMINISTRATOR:
        return administrator
    return policy.access is Access.PUBLIC


def authorize_runtime(auth: AuthManager, context: AuthContext | None, policy: Policy, *, legacy_allowed: bool = False) -> bool:
    """Evaluate a managed policy synchronously against the current runtime snapshot."""
    if context is None:
        return policy.access is Access.PUBLIC
    if context.method.startswith("legacy."):
        return legacy_allowed or policy.access is Access.PUBLIC
    identity = auth.resolve_runtime_identity(context)
    if identity is None:
        return False
    current, administrator = identity
    return _permitted(current, policy, administrator)


async def authorize(
    auth: AuthManager,
    context: AuthContext | None,
    policy: Policy,
    *,
    operation: str,
    source: str | None = None,
    audit: bool = True,
    legacy_allowed: bool = False,
) -> None:
    """Evaluate the current credential rather than its handshake snapshot."""
    if policy.access is Access.PUBLIC:
        return
    if context is None:
        raise AuthenticationRequired
    if context.method.startswith("legacy."):
        if legacy_allowed:
            return
        if audit:
            await auth.audit_authorization_denial(context, operation=operation, source=source)
        raise AuthorizationDenied
    current = await context.current_validator() if context.current_validator is not None else None
    if current is None:
        raise AuthenticationRequired
    administrator = False
    if policy.access is Access.ADMINISTRATOR:
        identity = await auth.describe_identity(current)
        administrator = identity is not None and identity["is_administrator"] is True
    allowed = _permitted(current, policy, administrator)
    if not allowed:
        if audit:
            await auth.audit_authorization_denial(current, operation=operation, source=source)
        raise AuthorizationDenied
