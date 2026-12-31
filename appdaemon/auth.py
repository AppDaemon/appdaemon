import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from threading import BoundedSemaphore
from types import MappingProxyType
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, TypeVar

from uuid import uuid4

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, VerificationError, VerifyMismatchError
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Table, Text, Column, and_, delete, or_, select, text, update
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.engine import CursorResult, Result
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import ColumnElement

from .storage import Base, Storage
from .auth_rate_limit import AuthRateLimiter

R = TypeVar("R")

_DUMMY_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$7/4zXeymVq5pRiMDC/loDA$gFFaGWwQJk1BfmJYrobagiLu8t0Y5TfAnP9m5MwUrng"


UTC = timezone.utc


def utcnow() -> datetime:
    return datetime.now(UTC)


def _uuid() -> str:
    return str(uuid4())


class AuthError(RuntimeError):
    pass


class AuthenticationError(AuthError):
    pass


class AuthorizationError(AuthError):
    pass


class CredentialSafetyError(AuthError):
    pass


@dataclass(frozen=True)
class PreferenceDefinition:
    """A supported JSON preference value and optional permitted values."""

    value_type: type
    choices: tuple[Any, ...] | None = None

    def __post_init__(self) -> None:
        if self.value_type not in (str, bool, int, float, list, dict, type(None)):
            raise ValueError("Unsupported preference value type")
        if self.choices is not None:
            if not isinstance(self.choices, tuple) or not self.choices:
                raise ValueError("Preference choices must be a non-empty tuple")
            if self.value_type in (list, dict) or any(type(value) is not self.value_type for value in self.choices):
                raise ValueError("Preference choices must match the value type")
            try:
                json.dumps(self.choices, allow_nan=False)
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid preference choices") from error

    def accepts(self, value: Any) -> bool:
        return type(value) is self.value_type and (self.choices is None or value in self.choices)


class PasswordPolicyError(AuthError):
    pass


class AuthConfigurationError(AuthError):
    pass


class ProtectedAdministratorError(AuthError):
    pass


def _one_row_updated(result: Result[Any]) -> bool:
    if not isinstance(result, CursorResult):
        raise AuthError("Authentication update did not return a cursor result")
    return result.rowcount == 1


class _AuditAction(str, Enum):
    ADMIN_BOOTSTRAP = "auth.admin.bootstrap"
    ADMIN_PASSWORD_RECOVERY = "auth.admin.password_recovery"
    AUTHENTICATION_SUCCEEDED = "auth.authentication.succeeded"
    AUTHENTICATION_FAILED = "auth.authentication.failed"
    USER_CREATED = "auth.user.created"
    USER_MODIFIED = "auth.user.modified"
    USER_RENAMED = "auth.user.renamed"
    USER_DELETED = "auth.user.deleted"
    USER_ENABLED = "auth.user.enabled"
    USER_DISABLED = "auth.user.disabled"
    PASSWORD_CHANGED = "auth.password.changed"
    PASSWORD_RESET = "auth.password.reset"
    PASSWORD_POLICY_OVERRIDE = "auth.password_policy.override"
    TOKEN_CREATED = "auth.token.created"
    TOKEN_MODIFIED = "auth.token.modified"
    TOKEN_REVOKED = "auth.token.revoked"
    TOKEN_DELETED = "auth.token.deleted"
    SESSION_CREATED = "auth.session.created"
    SESSION_REVOKED = "auth.session.revoked"
    GROUP_CREATED = "auth.group.created"
    GROUP_MODIFIED = "auth.group.modified"
    GROUP_RENAMED = "auth.group.renamed"
    GROUP_DELETED = "auth.group.deleted"
    MEMBERSHIP_CHANGED = "auth.membership.changed"
    CAPABILITY_ASSIGNED = "auth.capability.assigned"
    AUTHORIZATION_DENIED = "auth.authorization.denied"
    LEGACY_AUTHENTICATION = "auth.legacy.authentication"
    HTTP_AUTHENTICATION_REJECTED = "auth.http.rejected"
    STREAM_AUTHENTICATION = "auth.stream.authentication"
    STREAM_INVALIDATED = "auth.stream.invalidated"
    RUNTIME_RECOVERY = "auth.runtime.recovery"
    MANAGEMENT_REJECTED = "auth.management.rejected"
    RUNTIME_MANUAL_INVOKE = "runtime.manual.invoke"
    RUNTIME_APP_LIFECYCLE = "runtime.app.lifecycle"


user_group = Table(
    "auth_user_groups",
    Base.metadata,
    Column("user_id", String(36), ForeignKey("auth_users.id", ondelete="CASCADE"), primary_key=True),
    Column("group_id", String(36), ForeignKey("auth_capability_groups.id", ondelete="CASCADE"), primary_key=True),
)

group_capability = Table(
    "auth_group_capabilities",
    Base.metadata,
    Column("group_id", String(36), ForeignKey("auth_capability_groups.id", ondelete="CASCADE"), primary_key=True),
    Column("capability_id", String(128), ForeignKey("auth_capabilities.id", ondelete="CASCADE"), primary_key=True),
)

token_capability = Table(
    "auth_token_capabilities",
    Base.metadata,
    Column("token_id", String(36), ForeignKey("auth_access_tokens.id", ondelete="CASCADE"), primary_key=True),
    Column("capability_id", String(128), ForeignKey("auth_capabilities.id", ondelete="CASCADE"), primary_key=True),
)


class AuthUser(Base):
    __tablename__ = "auth_users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    modified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    groups: Mapped[list["AuthCapabilityGroup"]] = relationship(secondary=user_group, back_populates="users", lazy="raise")


class AuthCapability(Base):
    __tablename__ = "auth_capabilities"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)


class AuthCapabilityGroup(Base):
    __tablename__ = "auth_capability_groups"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    users: Mapped[list[AuthUser]] = relationship(secondary=user_group, back_populates="groups", lazy="raise")
    capabilities: Mapped[list[AuthCapability]] = relationship(secondary=group_capability, lazy="raise")


class AuthAccessToken(Base):
    __tablename__ = "auth_access_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    capabilities: Mapped[list[AuthCapability]] = relationship(secondary=token_capability)


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False, index=True)
    credential_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthUserPreference(Base):
    __tablename__ = "auth_user_preferences"

    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("auth_users.id", ondelete="CASCADE"), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    modified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


# Descriptive aliases for integrations and internal callers.
User = AuthUser
Capability = AuthCapability
CapabilityGroup = AuthCapabilityGroup
AccessToken = AuthAccessToken
Session = AuthSession


Index("ix_auth_users_enabled_username", AuthUser.enabled, AuthUser.username)
Index("ix_auth_tokens_expiration", AuthAccessToken.expires_at, AuthAccessToken.revoked_at)
Index("ix_auth_sessions_expiration", AuthSession.expires_at, AuthSession.revoked_at)
Index("ix_auth_sessions_revoked_at", AuthSession.revoked_at)
Index("ix_auth_sessions_last_activity_at", AuthSession.last_activity_at)


INITIAL_CAPABILITIES = {
    "auth.manage": ("Authentication administration", "Authentication and authorization administration"),
    "state.read": ("State read", "Entity state retrieval and subscriptions"),
    "state.write": ("State write", "Entity creation, updates and removal"),
    "event.listen": ("Event listen", "Event subscriptions"),
    "event.fire": ("Event fire", "Fire ordinary events"),
    "service.call": ("Service call", "Service invocation"),
    "logs.read": ("Log read", "AppDaemon log access, including audit records"),
    "scheduler.invoke": ("Scheduler invocation", "Manually dispatch scheduled callbacks"),
    "callback.invoke": ("Callback invocation", "Manually dispatch registered callbacks"),
}

ADMINISTRATORS_GROUP_ID = "00000000-0000-4000-8000-000000000001"

_management_actor: ContextVar[str | None] = ContextVar("auth_management_actor", default=None)
_management_actor_info: ContextVar[dict[str, str] | None] = ContextVar("auth_management_actor_info", default=None)
TECHNICAL_PASSWORD_MAX_BYTES = 4096


@dataclass(frozen=True)
class PasswordPolicy:
    enabled: bool = True
    min_length: int = 15
    max_length: int = 128
    reject_common_passwords: bool = True

    def as_dict(self) -> dict[str, bool | int]:
        return {
            "enabled": self.enabled,
            "min_length": self.min_length,
            "max_length": self.max_length,
            "reject_common_passwords": self.reject_common_passwords,
        }


@dataclass(frozen=True)
class AuthContext:
    principal: str
    user_id: str | None = None
    credential_id: str | None = None
    method: str = "anonymous"
    effective_capabilities: frozenset[str] = frozenset()
    current_validator: Callable[[], Awaitable["AuthContext | None"]] | None = None
    username: str | None = None
    display_name: str | None = None

    def has_capability(self, capability: str) -> bool:
        return capability in self.effective_capabilities

    def require_capability(self, capability: str) -> None:
        if not self.has_capability(capability):
            raise AuthorizationError(f"Capability denied: {capability}")

    async def has_capability_async(self, capability: str) -> bool:
        if self.current_validator is None:
            return self.has_capability(capability)
        current = await self.current_validator()
        return current is not None and current.has_capability(capability)

    async def require_capability_async(self, capability: str) -> None:
        if not await self.has_capability_async(capability):
            raise AuthorizationError(f"Capability denied: {capability}")


@dataclass(frozen=True)
class _RuntimeUser:
    username: str
    display_name: str
    enabled: bool
    administrator: bool
    capabilities: frozenset[str]


@dataclass(frozen=True)
class _RuntimeToken:
    user_id: str
    capabilities: frozenset[str]
    expires_at: datetime | None


@dataclass(frozen=True)
class _RuntimeSession:
    user_id: str
    expires_at: datetime | None
    last_activity_at: datetime


@dataclass(frozen=True)
class _RuntimeAuthorization:
    users: Mapping[str, _RuntimeUser]
    tokens: Mapping[str, _RuntimeToken]
    sessions: Mapping[str, _RuntimeSession]


@dataclass(frozen=True)
class RuntimeAuthorizationChange:
    users: frozenset[str] = frozenset()
    tokens: frozenset[str] = frozenset()
    sessions: frozenset[str] = frozenset()
    expired_tokens: frozenset[str] = frozenset()
    expired_sessions: frozenset[str] = frozenset()
    unrecoverable: bool = False
    identity_users: frozenset[str] = frozenset()


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class AuthManager:
    """Shared authentication and authorization foundation."""

    def __init__(
        self,
        storage: Storage | Any,
        *,
        config: Any = None,
        logger: logging.Logger | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        runtime_lifecycle: bool = True,
    ) -> None:
        if hasattr(storage, "storage"):
            ad = storage
            self.storage = getattr(ad, "storage")
            self.ad = ad
        else:
            self.storage = storage
            self.ad = None
        self.config = config
        self.logger = logger or logging.getLogger("AppDaemon.Auth")
        self.loop = loop
        self.runtime_lifecycle = runtime_lifecycle
        self._lifecycle_lock = None
        self._legacy_password: str | None = None
        self._legacy_work_factor = 12
        self._hash_semaphore = BoundedSemaphore(4)
        self.rate_limiter = AuthRateLimiter()
        self._runtime: _RuntimeAuthorization | None = None
        self._published_runtime: _RuntimeAuthorization | None = None
        self._runtime_revision = 0
        self._security_lock = asyncio.Lock()
        self._runtime_listeners: set[Callable[[RuntimeAuthorizationChange], None]] = set()
        self._recovery_task: asyncio.Task[None] | None = None
        self._disposed = False
        self._password_hasher = PasswordHasher(
            time_cost=3,
            memory_cost=65536,
            parallelism=4,
            hash_len=32,
            salt_len=16,
        )
        self._password_policy = self._read_password_policy(config)
        self._session_idle_timeout = self._read_timeout(config, "session_idle_timeout", 1800)
        self._session_max_lifetime = self._read_timeout(config, "session_max_lifetime", 86400)
        self._session_retention = self._read_timeout(config, "session_retention", 604800)
        self._allow_legacy_password = bool(getattr(config, "allow_legacy_password", False) if config is not None else False)
        self._capability_registry: dict[str, tuple[str, str]] = dict(INITIAL_CAPABILITIES)
        self._preference_namespaces: dict[str, tuple[object, Mapping[str, PreferenceDefinition]]] = {
            "admin": (
                object(),
                MappingProxyType({
                    "theme": PreferenceDefinition(str),
                    "language": PreferenceDefinition(str, ("auto", "en", "en-XA")),
                    "background-graphics": PreferenceDefinition(bool),
                    **{
                        f"metrics.{page}.collapsed": PreferenceDefinition(bool)
                        for page in ("threads", "states", "callbacks", "scheduler", "apps", "plugins", "extensions", "events", "services", "logs")
                    },
                }),
            ),
        }
        self._common_passwords = {
            "password",
            "password1",
            "password12",
            "password123",
            "123456",
            "123456789",
            "12345678",
            "1234567890",
            "qwerty",
            "qwerty123",
            "letmein",
            "welcome",
            "welcome1",
            "admin",
            "administrator",
            "admin123",
            "changeme",
            "iloveyou",
            "monkey",
            "dragon",
            "football",
            "baseball",
            "master",
            "sunshine",
            "princess",
            "login",
            "abc123",
            "111111",
            "000000",
            "aa123456",
            "654321",
            "666666",
            "121212",
            "0000000",
            "lovely",
            "freedom",
            "whatever",
            "donald",
            "batman",
            "trustno1",
            "hello",
            "charlie",
        }

    @staticmethod
    def _read_timeout(config: Any, name: str, default: int) -> int:
        value = getattr(config, name, default) if config is not None else default
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise AuthConfigurationError(f"{name} must be a non-negative integer")
        return value

    def _read_password_policy(self, config: Any) -> PasswordPolicy:
        policy = getattr(config, "password_policy", None) if config is not None else None
        if policy is None:
            return PasswordPolicy()
        return PasswordPolicy(
            enabled=bool(getattr(policy, "enabled", True)),
            min_length=int(getattr(policy, "min_length", 15)),
            max_length=int(getattr(policy, "max_length", 128)),
            reject_common_passwords=bool(getattr(policy, "reject_common_passwords", True)),
        )

    async def initialize(self) -> None:
        mode = getattr(self.config, "mode", None) if self.config is not None else None
        if self.runtime_lifecycle:
            self._acquire_runtime_lifecycle_lock()
        async with self.storage.begin() as session:
            for capability_id, (name, description) in self._capability_registry.items():
                existing = await session.get(AuthCapability, capability_id)
                if existing is None:
                    session.add(AuthCapability(id=capability_id, name=name, description=description))
                else:
                    existing.name = name
                    existing.description = description
            admin_group = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin_group is None:
                admin_group = AuthCapabilityGroup(
                    id=ADMINISTRATORS_GROUP_ID,
                    name="Administrators",
                    description="Built-in unrestricted administrator group",
                    is_system=True,
                )
                session.add(admin_group)
            else:
                admin_group.name = "Administrators"
                admin_group.description = "Built-in unrestricted administrator group"
                admin_group.is_system = True
            await session.flush()

            # Administrators retain authority through special resolution, so no capability
            # assignments are written to this protected group.
        if self._session_idle_timeout == 0 and self._session_max_lifetime == 0:
            self.logger.warning("Both interactive session timeout settings are disabled; sessions have infinite lifetime")
        await self.reload_runtime_state()
        if mode in {"managed", "managed_legacy"}:
            await self.ensure_interactive_administrator()

    async def ensure_interactive_administrator(self) -> None:
        async with self.storage.session() as session:
            administrator = await session.scalar(
                select(AuthUser.id)
                .join(user_group, AuthUser.id == user_group.c.user_id)
                .where(
                    user_group.c.group_id == ADMINISTRATORS_GROUP_ID,
                    AuthUser.enabled.is_(True),
                    AuthUser.password_hash.is_not(None),
                )
                .limit(1)
            )
        if administrator is None or not self.runtime_available:
            raise AuthConfigurationError("Managed authentication requires a usable interactive administrator")

    @property
    def runtime_revision(self) -> int:
        """Revision changes whenever managed authorization is invalidated or published."""
        return self._runtime_revision

    @property
    def runtime_available(self) -> bool:
        return self._runtime is not None

    def add_runtime_listener(self, listener: Callable[[RuntimeAuthorizationChange], None]) -> None:
        self._runtime_listeners.add(listener)

    def remove_runtime_listener(self, listener: Callable[[RuntimeAuthorizationChange], None]) -> None:
        self._runtime_listeners.discard(listener)

    def _notify_runtime_change(self, change: RuntimeAuthorizationChange) -> None:
        failure = None
        for listener in tuple(self._runtime_listeners):
            try:
                listener(change)
            except Exception as error:
                self.logger.error("Runtime authorization listener failed: %s", type(error).__name__)
                failure = error
        if failure is not None:
            raise AuthError("Runtime authorization notification failed") from failure

    async def _publish_runtime_state(self) -> None:
        now = utcnow()
        token_valid_time = or_(AuthAccessToken.expires_at.is_(None), AuthAccessToken.expires_at > now)
        session_query = select(AuthSession.id, AuthSession.user_id, AuthSession.expires_at, AuthSession.last_activity_at).where(
            AuthSession.revoked_at.is_(None),
            or_(AuthSession.expires_at.is_(None), AuthSession.expires_at > now),
        )
        if self._session_idle_timeout:
            session_query = session_query.where(AuthSession.last_activity_at > now - timedelta(seconds=self._session_idle_timeout))
        async with self.storage.session() as session:
            user_rows = (await session.execute(select(AuthUser.id, AuthUser.username, AuthUser.display_name, AuthUser.enabled))).all()
            memberships = (
                await session.execute(
                    select(user_group.c.user_id, user_group.c.group_id, group_capability.c.capability_id).select_from(
                        user_group.outerjoin(group_capability, user_group.c.group_id == group_capability.c.group_id)
                    )
                )
            ).all()
            token_rows = (await session.execute(select(AuthAccessToken.id, AuthAccessToken.user_id, AuthAccessToken.expires_at).where(AuthAccessToken.revoked_at.is_(None), token_valid_time))).all()
            token_caps = (
                await session.execute(
                    select(token_capability.c.token_id, token_capability.c.capability_id)
                    .join(AuthAccessToken, AuthAccessToken.id == token_capability.c.token_id)
                    .where(AuthAccessToken.revoked_at.is_(None), token_valid_time)
                )
            ).all()
            session_rows = (await session.execute(session_query)).all()

        user_caps: dict[str, set[str]] = {}
        administrators: set[str] = set()
        for user_id, group_id, capability in memberships:
            if group_id == ADMINISTRATORS_GROUP_ID:
                administrators.add(user_id)
            elif capability in self._capability_registry:
                user_caps.setdefault(user_id, set()).add(capability)
        users = {
            user_id: _RuntimeUser(
                username,
                display_name,
                enabled,
                user_id in administrators,
                self._effective_user_capabilities(enabled, user_id in administrators, user_caps.get(user_id, set())),
            )
            for user_id, username, display_name, enabled in user_rows
        }
        assigned: dict[str, set[str]] = {}
        for token_id, capability in token_caps:
            if capability in self._capability_registry:
                assigned.setdefault(token_id, set()).add(capability)
        tokens = {
            token_id: _RuntimeToken(user_id, frozenset(assigned.get(token_id, ())), expires_at) for token_id, user_id, expires_at in token_rows if expires_at is None or _as_utc(expires_at) > now
        }
        sessions = {
            session_id: _RuntimeSession(user_id, expires_at, last_activity)
            for session_id, user_id, expires_at, last_activity in session_rows
            if (expires_at is None or _as_utc(expires_at) > now) and (not self._session_idle_timeout or _as_utc(last_activity) + timedelta(seconds=self._session_idle_timeout) > now)
        }
        previous = self._published_runtime
        published = _RuntimeAuthorization(MappingProxyType(users), MappingProxyType(tokens), MappingProxyType(sessions))
        self._runtime = published
        self._runtime_revision += 1
        if previous is not None:

            def user_authorization(user: _RuntimeUser | None) -> tuple[bool, bool, frozenset[str]] | None:
                return None if user is None else (user.enabled, user.administrator, user.capabilities)

            changed_users = frozenset(user_id for user_id in previous.users.keys() | users.keys() if user_authorization(previous.users.get(user_id)) != user_authorization(users.get(user_id)))
            identity_users = frozenset(
                user_id for user_id in previous.users.keys() & users.keys()
                if (previous.users[user_id].username, previous.users[user_id].display_name)
                != (users[user_id].username, users[user_id].display_name)
            )
            changed_tokens = frozenset(token_id for token_id in previous.tokens.keys() | tokens.keys() if previous.tokens.get(token_id) != tokens.get(token_id))
            changed_sessions = frozenset(
                session_id
                for session_id in previous.sessions.keys() | sessions.keys()
                if previous.sessions.get(session_id) is None
                or sessions.get(session_id) is None
                or (
                    previous.sessions[session_id].user_id,
                    previous.sessions[session_id].expires_at,
                )
                != (sessions[session_id].user_id, sessions[session_id].expires_at)
            )
            expired_tokens = frozenset(
                token_id
                for token_id in changed_tokens
                if token_id not in tokens and (token := previous.tokens.get(token_id)) is not None and token.expires_at is not None and _as_utc(token.expires_at) <= now
            )
            expired_sessions = frozenset(
                session_id
                for session_id in changed_sessions
                if session_id not in sessions
                and (interactive := previous.sessions.get(session_id)) is not None
                and (
                    (interactive.expires_at is not None and _as_utc(interactive.expires_at) <= now)
                    or (self._session_idle_timeout and _as_utc(interactive.last_activity_at) + timedelta(seconds=self._session_idle_timeout) <= now)
                )
            )
            if changed_users or changed_tokens or changed_sessions or identity_users:
                self._notify_runtime_change(RuntimeAuthorizationChange(changed_users, changed_tokens, changed_sessions, expired_tokens, expired_sessions, identity_users=identity_users))
        self._published_runtime = published

    def _schedule_runtime_recovery(self) -> None:
        if self._disposed or self._published_runtime is None:
            return
        if self.ad is not None and self.ad.stopping:
            self.logger.warning("Authorization runtime recovery cannot start during AppDaemon retirement")
            return
        if self._recovery_task is None or self._recovery_task.done():
            self._recovery_task = asyncio.create_task(self._recover_runtime_state())
            if self.ad is not None:
                self.ad.own_task(self._recovery_task)
            self._recovery_task.add_done_callback(self._runtime_recovery_finished)

    def _runtime_recovery_finished(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self.logger.error("Runtime authorization recovery task failed: %s", type(error).__name__)

    async def _recover_runtime_state(self) -> None:
        async with self._security_lock:
            if self._disposed or self._runtime is not None:
                return
            try:
                await self._publish_runtime_state()
            except Exception as error:
                self._runtime = None
                self.logger.error("Runtime authorization recovery failed: %s", type(error).__name__)
                try:
                    self._notify_runtime_change(RuntimeAuthorizationChange(unrecoverable=True))
                finally:
                    await self._audit(self.storage, _AuditAction.RUNTIME_RECOVERY, outcome="failure", failure_category="unavailable")
            else:
                await self._audit(self.storage, _AuditAction.RUNTIME_RECOVERY, outcome="success")

    async def reload_runtime_state(self) -> None:
        """Reload managed authorization after startup or a failed mutation."""
        async with self._security_lock:
            self._runtime = None
            self._runtime_revision += 1
            try:
                await self._publish_runtime_state()
            except BaseException:
                self._runtime = None
                self._schedule_runtime_recovery()
                raise

    @asynccontextmanager
    async def _security_transaction(self, *, actor: AuthContext | None = None, administrator: bool = False) -> AsyncIterator[AsyncSession]:
        async with self._security_lock:
            if actor is not None:
                self.require_management_identity(actor, administrator=administrator)
                if _management_actor_info.get() is not None:
                    _management_actor_info.set(self._audit_identity(actor))
            self._runtime = None
            self._runtime_revision += 1
            try:
                async with self.storage.begin() as session:
                    yield session
                await self._publish_runtime_state()
            except asyncio.CancelledError:
                self._runtime = None
                self._schedule_runtime_recovery()
                raise
            except BaseException:
                self._runtime = None
                try:
                    await self._publish_runtime_state()
                except BaseException as error:
                    self._runtime = None
                    self.logger.error("Could not recover runtime authorization state: %s", type(error).__name__)
                    self._schedule_runtime_recovery()
                raise

    def _runtime_context(self, user_id: str, method: str, credential_id: str | None) -> AuthContext | None:
        runtime = self._runtime
        if runtime is None:
            return None
        user = runtime.users.get(user_id)
        if user is None or not user.enabled:
            return None
        now = utcnow()
        if method == "access_token":
            token = runtime.tokens.get(credential_id or "")
            if token is None or token.user_id != user_id or (token.expires_at is not None and _as_utc(token.expires_at) <= now):
                return None
            effective = token.capabilities & user.capabilities
        elif method == "session":
            interactive = runtime.sessions.get(credential_id or "")
            if interactive is None or interactive.user_id != user_id:
                return None
            if interactive.expires_at is not None and _as_utc(interactive.expires_at) <= now:
                return None
            if self._session_idle_timeout and _as_utc(interactive.last_activity_at) + timedelta(seconds=self._session_idle_timeout) <= now:
                return None
            effective = user.capabilities
        elif method == "password":
            effective = user.capabilities
        else:
            return None

        async def validate_current() -> AuthContext | None:
            return self._runtime_context(user_id, method, credential_id)

        return AuthContext(
            principal=f"user:{user_id}",
            user_id=user_id,
            credential_id=credential_id,
            method=method,
            effective_capabilities=effective,
            current_validator=validate_current,
            username=user.username,
            display_name=user.display_name,
        )

    def resolve_runtime_identity(self, context: AuthContext) -> tuple[AuthContext, bool] | None:
        """Resolve a credential and administrator status from the current snapshot."""
        if context.user_id is None:
            return None
        current = self._runtime_context(context.user_id, context.method, context.credential_id)
        runtime = self._runtime
        user = runtime.users.get(context.user_id) if runtime is not None else None
        if current is None or user is None:
            return None
        return current, current.method == "session" and user.administrator

    def require_management_identity(self, actor: AuthContext, *, administrator: bool = False) -> AuthContext:
        identity = self.resolve_runtime_identity(actor)
        if identity is None or identity[0].method != "session":
            raise AuthorizationError("Interactive session is no longer authorized")
        if administrator and not identity[1]:
            raise AuthorizationError("Administrator authorization is required")
        return identity[0]

    def runtime_credential_deadline(self, context: AuthContext) -> datetime | None:
        runtime = self._runtime
        if runtime is None or context.credential_id is None:
            return None
        if context.method == "access_token":
            token = runtime.tokens.get(context.credential_id)
            return _as_utc(token.expires_at) if token is not None and token.expires_at is not None else None
        if context.method == "session":
            session = runtime.sessions.get(context.credential_id)
            if session is None:
                return None
            deadlines = []
            if session.expires_at is not None:
                deadlines.append(_as_utc(session.expires_at))
            if self._session_idle_timeout:
                deadlines.append(_as_utc(session.last_activity_at) + timedelta(seconds=self._session_idle_timeout))
            return min(deadlines) if deadlines else None
        return None

    def register_capability(self, capability_id: str, name: str, description: str) -> None:
        if not capability_id or not capability_id.strip():
            raise AuthConfigurationError("Capability identifiers must not be empty")
        if self._capability_registry.get(capability_id) != (name, description):
            self._runtime_revision += 1
        self._capability_registry[capability_id] = (name, description)

    async def synchronize_capabilities(self) -> None:
        async with self._security_transaction() as session:
            for capability_id, (name, description) in self._capability_registry.items():
                existing = await session.get(AuthCapability, capability_id)
                if existing is None:
                    session.add(AuthCapability(id=capability_id, name=name, description=description))
                elif existing.name != name or existing.description != description:
                    existing.name = name
                    existing.description = description

    def get_password_policy(self) -> PasswordPolicy:
        return self._password_policy

    def configure_legacy(self, password: str | None, work_factor: int) -> None:
        """Configure the existing shared-password and bcrypt-cookie mechanism."""
        self._legacy_password = password
        self._legacy_work_factor = work_factor

    @property
    def legacy_requires_password(self) -> bool:
        return self._legacy_password is not None

    @property
    def legacy_compatibility_available(self) -> bool:
        return bool(self._legacy_password)

    @property
    def session_max_lifetime(self) -> int:
        return self._session_max_lifetime

    async def audit_http_rejection(self, category: str, *, source: str | None = None) -> None:
        await self._audit(
            self.storage,
            _AuditAction.HTTP_AUTHENTICATION_REJECTED,
            outcome="failure",
            method="http",
            source=source,
            failure_category=category,
        )

    async def audit_stream_authentication(self, context: AuthContext | None, *, method: str, source: str | None, failure_category: str | None = None) -> None:
        await self._audit(
            self.storage,
            _AuditAction.STREAM_AUTHENTICATION,
            outcome="success" if context is not None else "failure",
            actor=context.principal if context is not None else None,
            method=method,
            source=source,
            failure_category=failure_category,
            metadata=self._audit_identity(context),
        )

    async def audit_stream_invalidation(self, context: AuthContext, *, source: str | None, reason: str) -> None:
        await self._audit(
            self.storage,
            _AuditAction.STREAM_INVALIDATED,
            outcome="success",
            actor=context.principal,
            method=context.method,
            target=context.credential_id,
            source=source,
            metadata={**self._audit_identity(context), "reason": reason},
        )

    async def audit_authorization_denial(self, context: AuthContext, *, operation: str, source: str | None = None) -> None:
        await self._audit(
            self.storage,
            _AuditAction.AUTHORIZATION_DENIED,
            outcome="failure",
            actor=context.principal,
            method=context.method,
            target=operation,
            source=source,
            failure_category="insufficient_permissions",
            metadata=self._audit_identity(context),
        )

    async def audit_manual_invocation(self, context: AuthContext, *, kind: str, handle: str, outcome: str, source: str | None = None) -> None:
        await self._audit(
            self.storage,
            _AuditAction.RUNTIME_MANUAL_INVOKE,
            outcome="success" if outcome == "queued" else "failure",
            actor=context.principal,
            method=context.method,
            target=handle,
            source=source,
            metadata={**self._audit_identity(context), "kind": kind, "dispatch_outcome": outcome},
        )

    async def audit_app_lifecycle(
        self,
        context: AuthContext,
        *,
        app: str,
        operation_id: str,
        requested: str,
        outcome: str,
        source: str | None = None,
    ) -> None:
        success = outcome in {"accepted", "succeeded"}
        await self._audit(
            self.storage,
            _AuditAction.RUNTIME_APP_LIFECYCLE,
            outcome="success" if success else "failure",
            actor=context.principal,
            method=context.method,
            target=app,
            source=source,
            failure_category=None if success else f"lifecycle_{outcome}",
            metadata={
                **self._audit_identity(context),
                "operation_id": operation_id,
                "requested": requested,
                "operation_outcome": outcome,
            },
        )

    def _audit_identity(self, context: AuthContext | None) -> dict[str, str]:
        if context is None or context.user_id is None:
            return {}
        runtime = self._runtime
        user = runtime.users.get(context.user_id) if runtime is not None else None
        username = user.username if user is not None else context.username
        display_name = user.display_name if user is not None else context.display_name
        return {
            key: value for key, value in {
                "actor_user_id": context.user_id,
                "actor_username": username,
                "actor_display_name": display_name,
            }.items() if value is not None
        }

    async def describe_identity(self, context: AuthContext) -> dict[str, Any] | None:
        username = display_name = None
        is_administrator = False
        user_id = context.user_id
        if user_id is not None:
            current = self._runtime_context(user_id, context.method, context.credential_id)
            if current is None:
                return None
            context = current
            runtime = self._runtime
            user = runtime.users.get(user_id) if runtime is not None else None
            if user is None or not user.enabled:
                return None
            username, display_name = user.username, user.display_name
            is_administrator = context.method == "session" and user.administrator
        return {
            "principal": context.principal,
            "user_id": context.user_id,
            "username": username,
            "display_name": display_name,
            "auth_method": context.method,
            "is_administrator": is_administrator,
            "capabilities": sorted(context.effective_capabilities),
        }

    @staticmethod
    def _legacy_context(authenticated: bool, method: str) -> AuthContext:
        return AuthContext(
            principal="legacy.authenticated" if authenticated else "legacy.anonymous",
            method=method,
        )

    def legacy_anonymous_context(self) -> AuthContext | None:
        if self.legacy_requires_password:
            return None
        return self._legacy_context(False, "legacy.anonymous")

    def _legacy_password_matches(self, supplied: object) -> bool:
        if self._legacy_password is None or not isinstance(supplied, str):
            return False
        try:
            return hmac.compare_digest(supplied.encode("utf-8"), self._legacy_password.encode("utf-8"))
        except UnicodeError:
            return False

    async def _legacy_cookie_matches(self, cookie: object) -> bool:
        password = self._legacy_password
        if password is None or not isinstance(cookie, str):
            return False
        if re.fullmatch(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}", cookie) is None or cookie[4:6] != f"{int(self._legacy_work_factor):02d}":
            return False

        def verify() -> bool:
            with self._hash_semaphore:
                try:
                    return bcrypt.checkpw(password.encode("utf-8"), cookie.encode("utf-8"))
                except (ValueError, UnicodeError):
                    return False

        return await self._run_blocking(verify)

    async def _audit_legacy(self, context: AuthContext | None, method: str, source: str | None) -> None:
        await self._audit(
            self.storage,
            _AuditAction.LEGACY_AUTHENTICATION,
            outcome="success" if context is not None else "failure",
            actor=context.principal if context is not None else None,
            method=method,
            source=source,
            failure_category=None if context is not None else "invalid_credentials",
        )

    async def authenticate_legacy_browser(self, password: object, *, source: str | None = None) -> AuthContext | None:
        context = self._legacy_context(True, "legacy.password") if self._legacy_password_matches(password) else None
        await self._audit_legacy(context, "legacy.browser", source)
        return context

    async def create_legacy_cookie(self, context: AuthContext) -> str:
        password = self._legacy_password
        if context.principal != "legacy.authenticated" or context.method != "legacy.password" or password is None:
            raise AuthenticationError("Legacy password authentication is required")

        def create() -> str:
            with self._hash_semaphore:
                return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(self._legacy_work_factor)).decode("ascii")

        return await self._run_blocking(create)

    async def authenticate_legacy_http(
        self,
        *,
        cookie: str | None = None,
        header: str | None = None,
        query: str | None = None,
        cookie_only: bool = False,
        source: str | None = None,
    ) -> AuthContext | None:
        if not self.legacy_requires_password:
            return self.legacy_anonymous_context()
        if cookie is not None:
            valid = await self._legacy_cookie_matches(cookie)
            method = "legacy.cookie"
        elif not cookie_only:
            valid = self._legacy_password_matches(header) or self._legacy_password_matches(query)
            method = "legacy.password"
        else:
            valid = False
            method = "legacy.cookie"
        context = self._legacy_context(True, method) if valid else None
        if context is None and (cookie is not None or header is not None or query is not None):
            await self._audit_legacy(None, "legacy.http", source)
        return context

    async def authenticate_legacy_stream(self, *, password: object = None, cookie: object = None, source: str | None = None) -> AuthContext | None:
        context = self.legacy_anonymous_context()
        if context is None and self._legacy_password_matches(password):
            context = self._legacy_context(True, "legacy.password")
        elif context is None and cookie is not None and await self._legacy_cookie_matches(cookie):
            context = self._legacy_context(True, "legacy.cookie")
        await self._audit_legacy(context, "legacy.stream", source)
        return context

    async def authenticate_legacy_route(self, *, cookie: str | None, token: str | None, valid_tokens: list[str], source: str | None = None) -> AuthContext | None:
        if not self.legacy_requires_password or not valid_tokens:
            return self._legacy_context(False, "legacy.anonymous")
        if cookie is not None:
            return await self.authenticate_legacy_http(cookie=cookie, cookie_only=True, source=source)
        if token in valid_tokens:
            return self._legacy_context(True, "legacy.route_token")
        if token is not None:
            await self._audit_legacy(None, "legacy.route", source)
        return None

    def _acquire_runtime_lifecycle_lock(self) -> None:
        storage_dir = getattr(getattr(self, "storage", None), "storage_dir", None)
        if storage_dir is None:
            return
        storage_dir.mkdir(parents=True, exist_ok=True)
        lock_path = storage_dir / ".auth-admin.lock"
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 30
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, b"\0")
            while True:
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    self._lifecycle_lock = descriptor
                    return
                except OSError:
                    if time.monotonic() >= deadline:
                        os.close(descriptor)
                        raise AuthConfigurationError("Timed out waiting for an offline authentication operation to finish")
                    time.sleep(0.05)
            return
        import fcntl

        deadline = time.monotonic() + 30
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self._lifecycle_lock = descriptor
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(descriptor)
                    raise AuthConfigurationError("Timed out waiting for an offline authentication operation to finish")
                time.sleep(0.05)

    async def dispose(self) -> None:
        self._disposed = True
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            await asyncio.gather(self._recovery_task, return_exceptions=True)
        async with self._security_lock:
            self._runtime = None
            self._runtime_revision += 1
            self._notify_runtime_change(RuntimeAuthorizationChange(unrecoverable=True))
            self._runtime_listeners.clear()
        if self._lifecycle_lock is not None:
            if os.name == "nt":
                import msvcrt

                os.lseek(self._lifecycle_lock, 0, os.SEEK_SET)
                msvcrt.locking(self._lifecycle_lock, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._lifecycle_lock, fcntl.LOCK_UN)
            os.close(self._lifecycle_lock)
            self._lifecycle_lock = None

    def validate_password(
        self,
        password: str,
        *,
        force: bool = False,
        actor_can_override: bool = False,
    ) -> None:
        if not isinstance(password, str) or password == "":
            raise CredentialSafetyError("Password must be a non-empty string")
        if len(password.encode("utf-8")) > TECHNICAL_PASSWORD_MAX_BYTES:
            raise CredentialSafetyError("Password exceeds the technical 4096-byte limit")
        if force and not actor_can_override:
            raise AuthorizationError("Password policy override requires administrator authorization")

        policy = self._password_policy
        if force or not policy.enabled:
            return
        if len(password) < policy.min_length:
            raise PasswordPolicyError(f"Password must contain at least {policy.min_length} characters")
        if len(password) > policy.max_length:
            raise PasswordPolicyError(f"Password must contain at most {policy.max_length} characters")
        if policy.reject_common_passwords and password.strip().casefold() in self._common_passwords:
            raise PasswordPolicyError("Password is too common")

    async def hash_password(self, password: str) -> str:
        def _hash() -> str:
            self._hash_semaphore.acquire()
            try:
                return self._password_hasher.hash(password)
            finally:
                self._hash_semaphore.release()

        return await self._run_blocking(_hash)

    async def verify_password(self, password: str, encoded: str) -> bool:
        def _verify() -> bool:
            if not password or len(password.encode("utf-8")) > TECHNICAL_PASSWORD_MAX_BYTES:
                return False
            self._hash_semaphore.acquire()
            try:
                try:
                    self._password_hasher.verify(encoded, password)
                    return True
                except (VerifyMismatchError, VerificationError, Argon2Error):
                    return False
            finally:
                self._hash_semaphore.release()

        return await self._run_blocking(_verify)

    async def password_hash_needs_rehash(self, encoded: str) -> bool:
        return await self._run_blocking(self._password_hasher.check_needs_rehash, encoded)

    async def _run_blocking(self, function: Callable[..., R], *args: Any) -> R:
        if self.ad is not None:
            return await self.ad.run_in_executor(function, *args)
        return await asyncio.to_thread(function, *args)

    @staticmethod
    def _validate_username(username: str) -> None:
        if not isinstance(username, str) or not username or len(username) > 255 or username.strip() != username:
            raise CredentialSafetyError("Username must be 1-255 characters without surrounding whitespace")

    async def create_user(
        self,
        username: str,
        display_name: str,
        *,
        password: str | None = None,
        force_password_policy: bool = False,
        actor_can_override: bool = False,
        enabled: bool = True,
        actor: AuthContext | None = None,
    ) -> AuthUser:
        self._validate_username(username)
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            if await session.scalar(select(AuthUser).where(AuthUser.username == username)):
                raise AuthError("A user with that username already exists")
            password_hash = None
            if password is not None:
                self.validate_password(
                    password,
                    force=force_password_policy,
                    actor_can_override=actor_can_override,
                )
                password_hash = await self.hash_password(password)
            user = AuthUser(
                username=username,
                display_name=display_name,
                password_hash=password_hash,
                enabled=enabled,
            )
            session.add(user)
            await session.flush()
            await self._audit(
                session,
                _AuditAction.USER_CREATED,
                outcome="success",
                actor="system",
                target=username,
                metadata={"user_id": user.id, "passwordless": password is None, "policy_override": force_password_policy},
            )
            return user

    async def set_password(
        self,
        user_id: str,
        password: str,
        *,
        force: bool = False,
        actor_can_override: bool = False,
        recovery: bool = False,
        actor: AuthContext | None = None,
    ) -> AuthUser:
        self.validate_password(password, force=force, actor_can_override=actor_can_override)
        password_hash = await self.hash_password(password)
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            user.password_hash = password_hash
            user.modified_at = utcnow()
            await session.execute(__import__("sqlalchemy").update(AuthSession).where(AuthSession.user_id == user.id).where(AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
            action = _AuditAction.PASSWORD_RESET if recovery else _AuditAction.PASSWORD_CHANGED
            await self._audit(
                session,
                action,
                outcome="success",
                actor="system",
                target=user.username,
                metadata={"user_id": user.id, "policy_override": force},
            )
            await session.flush()
            return user

    async def change_own_password(self, actor: AuthContext, current_password: str, new_password: str, *, force: bool = False) -> None:
        self.validate_password(new_password, force=force, actor_can_override=force)
        password_hash = await self.hash_password(new_password)
        async with self._security_transaction(actor=actor, administrator=force) as session:
            user = await session.get(AuthUser, actor.user_id) if actor.user_id else None
            if user is None or user.password_hash is None or not await self.verify_password(current_password, user.password_hash):
                raise CredentialSafetyError("Current password is incorrect")
            user.password_hash = password_hash
            user.modified_at = utcnow()
            await session.execute(update(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
            await self._audit(
                session, _AuditAction.PASSWORD_CHANGED, outcome="success", actor=actor.principal,
                target=user.username, metadata={**self._audit_identity(actor), "user_id": user.id, "policy_override": force},
            )

    async def authenticate_password(self, username: str, password: str, *, source: str | None = None) -> AuthContext:
        async with self.storage.session() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None or not user.enabled or user.password_hash is None or not await self.verify_password(password, user.password_hash):
                await self._audit(
                    session,
                    _AuditAction.AUTHENTICATION_FAILED,
                    outcome="failure",
                    actor=username,
                    target=username,
                    method="password",
                    failure_category="invalid_credentials",
                    source=source,
                )
                raise AuthenticationError("Invalid username or password")
            password_hash = user.password_hash
            upgraded = await self.hash_password(password) if await self.password_hash_needs_rehash(password_hash) else password_hash
            async with self.storage.begin() as success_session:
                result = await success_session.execute(
                    update(AuthUser)
                    .where(
                        AuthUser.id == user.id,
                        AuthUser.username == username,
                        AuthUser.enabled.is_(True),
                        AuthUser.password_hash == password_hash,
                    )
                    .values(password_hash=upgraded, last_login_at=utcnow())
                )
                if not _one_row_updated(result):
                    raise AuthenticationError("Invalid username or password")
        await self._audit(
            self.storage,
            _AuditAction.AUTHENTICATION_SUCCEEDED,
            outcome="success",
            actor=f"user:{user.id}",
            target=username,
            method="password",
            source=source,
            metadata={"actor_user_id": user.id, "actor_username": username},
        )
        context = self._runtime_context(user.id, "password", None)
        if context is None:
            raise AuthenticationError("Invalid username or password")
        return context

    def _effective_user_capabilities(self, enabled: bool, administrator: bool, group_capabilities: set[str]) -> frozenset[str]:
        if not enabled:
            return frozenset()
        if administrator:
            return frozenset(self._capability_registry)
        return frozenset(group_capabilities & self._capability_registry.keys())

    async def _user_capabilities(self, session: AsyncSession, user: AuthUser) -> frozenset[str]:
        rows = (
            await session.execute(
                select(user_group.c.group_id, group_capability.c.capability_id)
                .select_from(user_group.outerjoin(group_capability, user_group.c.group_id == group_capability.c.group_id))
                .where(user_group.c.user_id == user.id)
            )
        ).all()
        administrator = any(group_id == ADMINISTRATORS_GROUP_ID for group_id, _ in rows)
        capabilities = {capability for _, capability in rows if capability is not None}
        return self._effective_user_capabilities(user.enabled, administrator, capabilities)

    async def get_user_capabilities(self, user_id: str) -> set[str]:
        async with self.storage.session() as session:
            user = await session.get(AuthUser, user_id)
            return set(await self._user_capabilities(session, user)) if user is not None else set()

    async def list_users(self) -> list[dict[str, Any]]:
        async with self.storage.session() as session:
            users = (await session.scalars(select(AuthUser).order_by(AuthUser.username))).all()
            return [await self._describe_user(session, user) for user in users]

    async def get_user(self, username: str) -> dict[str, Any]:
        async with self.storage.session() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            return await self._describe_user(session, user)

    async def get_user_by_id(self, user_id: str) -> dict[str, Any]:
        async with self.storage.session() as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            return await self._describe_user(session, user)

    async def _describe_user(self, session: AsyncSession, user: AuthUser) -> dict[str, Any]:
        groups = (
            await session.scalars(
                select(AuthCapabilityGroup).join(user_group, AuthCapabilityGroup.id == user_group.c.group_id).where(user_group.c.user_id == user.id).order_by(AuthCapabilityGroup.name)
            )
        ).all()
        administrator = any(group.id == ADMINISTRATORS_GROUP_ID for group in groups)
        capabilities = set(
            (
                await session.scalars(
                    select(AuthCapability.id)
                    .join(group_capability, AuthCapability.id == group_capability.c.capability_id)
                    .join(user_group, group_capability.c.group_id == user_group.c.group_id)
                    .where(user_group.c.user_id == user.id)
                )
            ).all()
        )
        capabilities = self._effective_user_capabilities(user.enabled, administrator, capabilities)
        return {
            "id": user.id,
            "username": user.username,
            "display_name": user.display_name,
            "enabled": user.enabled,
            "has_password": user.password_hash is not None,
            "is_administrator": administrator,
            "groups": [{"id": group.id, "name": group.name, "is_system": group.is_system} for group in groups],
            "capabilities": sorted(capabilities),
            "created_at": user.created_at.isoformat(),
            "modified_at": user.modified_at.isoformat(),
            "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        }

    async def update_user(self, user_id: str, display_name: str, *, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            user.display_name = display_name
            user.modified_at = utcnow()
            await self._audit(session, _AuditAction.USER_MODIFIED, outcome="success", target=user.username, metadata={"user_id": user.id, "display_name": display_name})

    async def rename_user(self, user_id: str, username: str, *, actor: AuthContext | None = None) -> None:
        self._validate_username(username)
        try:
            async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
                user = await session.get(AuthUser, user_id)
                if user is None:
                    raise AuthenticationError("User does not exist")
                if user.username == username:
                    return
                old_name = user.username
                user.username = username
                user.modified_at = utcnow()
                await session.flush()
                await self._audit(session, _AuditAction.USER_RENAMED, outcome="success", target=user.id,
                                  metadata={"user_id": user.id, "old_username": old_name, "new_username": username})
        except IntegrityError as error:
            raise AuthError("A user with that username already exists") from error

    def list_capabilities(self) -> list[dict[str, str]]:
        return [{"id": key, "name": value[0], "description": value[1]} for key, value in sorted(self._capability_registry.items())]

    async def list_groups(self) -> list[dict[str, Any]]:
        async with self.storage.session() as session:
            groups = (await session.scalars(select(AuthCapabilityGroup).order_by(AuthCapabilityGroup.name))).all()
            return [await self._describe_group(session, group) for group in groups]

    async def get_group(self, name: str) -> dict[str, Any]:
        async with self.storage.session() as session:
            group = await session.scalar(select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == name))
            if group is None:
                raise AuthError("Capability group does not exist")
            return await self._describe_group(session, group)

    async def get_group_by_id(self, group_id: str) -> dict[str, Any]:
        async with self.storage.session() as session:
            group = await session.get(AuthCapabilityGroup, group_id)
            if group is None:
                raise AuthenticationError("Capability group does not exist")
            return await self._describe_group(session, group)

    async def _describe_group(self, session: AsyncSession, group: AuthCapabilityGroup) -> dict[str, Any]:
        await session.refresh(group, attribute_names=["users", "capabilities"])
        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "is_system": group.is_system,
            "is_administrators": group.id == ADMINISTRATORS_GROUP_ID,
            "capabilities": sorted(cap.id for cap in group.capabilities),
            "users": sorted(user.username for user in group.users),
            "created_at": group.created_at.isoformat(),
        }

    async def update_group(self, group_id: str, description: str, *, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            group = await session.get(AuthCapabilityGroup, group_id)
            if group is None:
                raise AuthenticationError("Capability group does not exist")
            if group.is_system or group.id == ADMINISTRATORS_GROUP_ID:
                raise ProtectedAdministratorError("Built-in groups cannot be modified")
            group.description = description
            await self._audit(session, _AuditAction.GROUP_MODIFIED, outcome="success", target=group.name, metadata={"group_id": group.id, "description": description})

    async def rename_group(self, group_id: str, name: str, *, actor: AuthContext | None = None) -> None:
        if not isinstance(name, str) or not name or len(name) > 255 or name.strip() != name:
            raise CredentialSafetyError("Group name must be 1-255 characters without surrounding whitespace")
        try:
            async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
                group = await session.get(AuthCapabilityGroup, group_id)
                if group is None:
                    raise AuthenticationError("Capability group does not exist")
                if group.is_system or group.id == ADMINISTRATORS_GROUP_ID:
                    raise ProtectedAdministratorError("Built-in groups cannot be modified")
                if group.name == name:
                    return
                old_name = group.name
                group.name = name
                await session.flush()
                await self._audit(session, _AuditAction.GROUP_RENAMED, outcome="success", target=group.id,
                                  metadata={"group_id": group.id, "old_name": old_name, "new_name": name})
        except IntegrityError as error:
            raise AuthError("A capability group with that name already exists") from error

    async def add_user_to_group(self, user_id: str, group_id: str, *, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            group = await session.get(AuthCapabilityGroup, group_id)
            if user is None or group is None:
                raise AuthenticationError("User or capability group does not exist")
            await session.refresh(user, attribute_names=["groups"])
            await session.refresh(group, attribute_names=["users"])
            if group not in user.groups:
                user.groups.append(group)
            await self._audit(
                session,
                _AuditAction.MEMBERSHIP_CHANGED,
                outcome="success",
                actor="system",
                target=user.username,
                metadata={"user_id": user.id, "group": group.name, "group_id": group.id, "action": "add"},
            )

    async def remove_user_from_group(self, user_id: str, group_id: str, *, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            group = await session.get(AuthCapabilityGroup, group_id)
            if user is None or group is None:
                raise AuthenticationError("User or capability group does not exist")
            await session.refresh(user, attribute_names=["groups"])
            await session.refresh(group, attribute_names=["users"])
            if group.id == ADMINISTRATORS_GROUP_ID:
                await self._enforce_last_administrator(session, removing_user_id=user.id)
            if group in user.groups:
                user.groups.remove(group)
            await self._audit(
                session,
                _AuditAction.MEMBERSHIP_CHANGED,
                outcome="success",
                actor="system",
                target=user.username,
                metadata={"user_id": user.id, "group": group.name, "group_id": group.id, "action": "remove"},
            )

    async def _enforce_last_administrator(self, session, *, removing_user_id: str) -> None:
        result = await session.execute(
            select(AuthUser)
            .join(user_group, AuthUser.id == user_group.c.user_id)
            .where(user_group.c.group_id == ADMINISTRATORS_GROUP_ID)
            .where(AuthUser.enabled.is_(True))
            .where(AuthUser.password_hash.is_not(None))
        )
        administrators = list(result.scalars().unique().all())
        if len(administrators) == 1 and administrators[0].id == removing_user_id:
            raise ProtectedAdministratorError("The last usable administrator cannot be removed")

    async def disable_user(self, user_id: str, *, actor: AuthContext | None = None) -> AuthUser:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            await session.refresh(user, attribute_names=["groups"])
            if user.enabled:
                admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
                if admin is not None:
                    await session.refresh(admin, attribute_names=["users"])
                    if user in admin.users:
                        await self._enforce_last_administrator(session, removing_user_id=user.id)
            user.enabled = False
            await session.execute(__import__("sqlalchemy").update(AuthSession).where(AuthSession.user_id == user.id).where(AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
            await self._audit(session, _AuditAction.USER_DISABLED, outcome="success", target=user.username, metadata={"user_id": user.id})
            return user

    async def enable_user(self, user_id: str, *, actor: AuthContext | None = None) -> AuthUser:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            user.enabled = True
            await self._audit(session, _AuditAction.USER_ENABLED, outcome="success", target=user.username, metadata={"user_id": user.id})
            return user

    async def delete_user(self, user_id: str, *, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            await session.refresh(user, attribute_names=["groups"])
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is not None:
                await session.refresh(admin, attribute_names=["users"])
                if user in admin.users:
                    await self._enforce_last_administrator(session, removing_user_id=user.id)
            await self._audit(session, _AuditAction.USER_DELETED, outcome="success", target=user.username, metadata={"user_id": user.id})
            await session.delete(user)

    async def bootstrap_administrator(
        self,
        username: str,
        password: str,
        *,
        display_name: str = "Administrator",
        force: bool = False,
    ) -> AuthUser:
        self._validate_username(username)
        self.validate_password(password, force=force, actor_can_override=True)
        password_hash = await self.hash_password(password)
        async with self._security_transaction() as session:
            # Serialize the empty-database check with concurrent user creation.
            await session.execute(text("BEGIN IMMEDIATE"))
            existing = await session.scalar(select(AuthUser).limit(1))
            if existing is not None:
                raise AuthError("Authentication has already been provisioned")
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is None:
                raise AuthError("Administrators group is not initialized")
            user = AuthUser(username=username, display_name=display_name, password_hash=password_hash, enabled=True)
            session.add(user)
            await session.flush()
            await session.execute(user_group.insert().values(user_id=user.id, group_id=admin.id))
            await self._audit(
                session,
                _AuditAction.USER_CREATED,
                outcome="success",
                actor="system",
                target=username,
                metadata={"user_id": user.id, "passwordless": False},
            )
            await self._audit(
                session,
                _AuditAction.MEMBERSHIP_CHANGED,
                outcome="success",
                actor="system",
                target=username,
                metadata={"user_id": user.id, "group_id": admin.id, "group": "Administrators", "action": "add"},
            )
            await self._audit(
                session,
                _AuditAction.ADMIN_BOOTSTRAP,
                outcome="success",
                actor="system",
                target=user.id,
                method="offline",
                metadata={"username": username, "password_policy_override": force},
            )
            return user

    async def create_access_token(
        self,
        user_id: str,
        name: str,
        *,
        expires_at: datetime | None = None,
        capabilities: set[str] | list[str] | None = None,
        actor: AuthContext | None = None,
        administrator: bool = False,
    ) -> tuple[AuthAccessToken, str]:
        credential = "ad_at_" + secrets.token_urlsafe(32)
        credential_hash = hashlib.sha256(credential.encode("ascii")).hexdigest()
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            if actor is not None and not administrator and actor.user_id != user.id:
                raise AuthorizationError("Resource is not available")
            if actor is not None and expires_at is not None and _as_utc(expires_at) <= utcnow():
                raise CredentialSafetyError("Expiration must be in the future")
            owner_caps = await self._user_capabilities(session, user)
            assigned = set(capabilities or ())
            unknown = assigned - set(self._capability_registry)
            if unknown:
                raise AuthError("Unrecognized capabilities cannot be assigned")
            exceeding = assigned - owner_caps
            if exceeding:
                raise AuthError("Token capabilities cannot exceed the owner's current effective capabilities")
            token = AuthAccessToken(
                user_id=user.id,
                name=name,
                credential_hash=credential_hash,
                expires_at=expires_at,
            )
            session.add(token)
            await session.flush()
            for capability_id in assigned:
                capability = await session.get(AuthCapability, capability_id)
                if capability is not None:
                    await session.execute(
                        token_capability.insert().values(
                            token_id=token.id,
                            capability_id=capability_id,
                        )
                    )
            await self._audit(
                session,
                _AuditAction.TOKEN_CREATED,
                outcome="success",
                actor="system" if actor is None else actor.principal,
                target=token.id,
                metadata={"owner": user.username, "user_id": user.id, "name": name, "expires": expires_at.isoformat() if expires_at else None},
            )
            return token, credential

    async def validate_access_token(self, credential: str) -> AuthContext | None:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        async with self.storage.session() as session:
            token = await session.scalar(select(AuthAccessToken).where(AuthAccessToken.credential_hash == credential_hash))
            if token is None or token.revoked_at is not None:
                return None
            if token.expires_at is not None:
                expires = token.expires_at
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=UTC)
                if expires <= now:
                    return None
            user_id = token.user_id
        async with self.storage.begin() as session:
            stored = await session.get(AuthAccessToken, token.id)
            if stored is not None:
                stored.last_used_at = now
        return self._runtime_context(user_id, "access_token", token.id)

    async def revoke_access_token(self, token_id: str, *, actor: AuthContext | None = None, administrator: bool = False) -> None:
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            token = await session.get(AuthAccessToken, token_id)
            if actor is not None and (token is None or (not administrator and token.user_id != actor.user_id)):
                raise AuthorizationError("Resource is not available")
            if token is None:
                raise AuthError("Access token does not exist")
            token.revoked_at = utcnow()
            await self._audit(session, _AuditAction.TOKEN_REVOKED, outcome="success", target=token_id)

    async def delete_revoked_access_token(self, token_id: str, *, actor: AuthContext, administrator: bool = True) -> None:
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            token = await session.get(AuthAccessToken, token_id)
            if token is None:
                raise AuthorizationError("Resource is not available")
            if token.revoked_at is None:
                raise CredentialSafetyError("Only revoked access tokens can be deleted")
            await self._audit(
                session,
                _AuditAction.TOKEN_DELETED,
                outcome="success",
                target=token_id,
                metadata={"owner": token.user_id},
            )
            await session.delete(token)

    def _register_extension_preferences(
        self, extension_id: str, definitions: Mapping[str, PreferenceDefinition], owner: object
    ) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", extension_id):
            raise ValueError("Invalid preference namespace for extension")
        if extension_id in self._preference_namespaces:
            raise ValueError("Preference namespace is already registered")
        if not isinstance(definitions, Mapping) or not 1 <= len(definitions) <= 64:
            raise ValueError("Preference definitions must be a non-empty mapping of at most 64 keys")
        copied = dict(definitions)
        if not all(
            isinstance(key, str)
            and re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", key)
            and isinstance(definition, PreferenceDefinition)
            for key, definition in copied.items()
        ):
            raise ValueError("Invalid preference definition")
        self._preference_namespaces[extension_id] = (owner, MappingProxyType(copied))

    def _unregister_extension_preferences(self, extension_id: str, owner: object) -> None:
        registered = self._preference_namespaces.get(extension_id)
        if registered is None or registered[0] is not owner:
            raise ValueError("Preference namespace is not owned by this extension context")
        del self._preference_namespaces[extension_id]

    def _preference_definitions(self, namespace: str) -> Mapping[str, PreferenceDefinition]:
        registered = self._preference_namespaces.get(namespace)
        if registered is None:
            raise CredentialSafetyError("Unregistered preference namespace")
        return registered[1]

    async def get_user_preferences(self, actor: AuthContext, namespace: str) -> dict[str, Any]:
        current = self.require_management_identity(actor)
        definitions = self._preference_definitions(namespace)
        async with self.storage.session() as session:
            rows = (await session.execute(
                select(AuthUserPreference).where(
                    AuthUserPreference.user_id == current.user_id,
                    AuthUserPreference.namespace == namespace,
                )
            )).scalars().all()
        result: dict[str, Any] = {}
        for row in rows:
            definition = definitions.get(row.key)
            if definition is None:
                self.logger.warning("Ignoring unregistered preference key in namespace %s", namespace)
                continue
            try:
                value = json.loads(row.value_json)
            except json.JSONDecodeError:
                self.logger.warning("Ignoring malformed preference value in namespace %s", namespace)
                continue
            if not definition.accepts(value):
                self.logger.warning("Ignoring invalid preference value in namespace %s", namespace)
                continue
            result[row.key] = value
        return result

    async def set_user_preferences(self, actor: AuthContext, namespace: str, preferences: dict[str, Any]) -> dict[str, Any]:
        current = self.require_management_identity(actor)
        definitions = self._preference_definitions(namespace)
        if not isinstance(preferences, dict) or len(preferences) > 64:
            raise CredentialSafetyError("Invalid preferences")
        encoded_preferences: dict[str, str] = {}
        for key, value in preferences.items():
            definition = definitions.get(key) if isinstance(key, str) else None
            if definition is None:
                raise CredentialSafetyError("Unsupported preference key")
            if not definition.accepts(value):
                raise CredentialSafetyError("Invalid preference value")
            try:
                encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError) as error:
                raise CredentialSafetyError("Invalid preference value") from error
            if len(encoded) > 16384:
                raise CredentialSafetyError("Preference value is too large")
            encoded_preferences[key] = encoded
        async with self.storage.begin() as session:
            user = await session.get(AuthUser, current.user_id)
            if user is None or not user.enabled:
                raise AuthorizationError("Interactive session is no longer authorized")
            for key, encoded in encoded_preferences.items():
                row = await session.scalar(select(AuthUserPreference).where(
                    AuthUserPreference.user_id == current.user_id,
                    AuthUserPreference.namespace == namespace,
                    AuthUserPreference.key == key,
                ))
                if row is None:
                    session.add(AuthUserPreference(
                        user_id=current.user_id,
                        namespace=namespace,
                        key=key,
                        value_json=encoded,
                    ))
                else:
                    row.value_json = encoded
                    row.modified_at = utcnow()
        return await self.get_user_preferences(actor, namespace)

    async def create_group(
        self,
        name: str,
        description: str,
        *,
        is_system: bool = False,
        actor: AuthContext | None = None,
    ) -> AuthCapabilityGroup:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            existing = await session.scalar(select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == name))
            if existing is not None:
                raise AuthError("A capability group with that name already exists")
            group = AuthCapabilityGroup(
                name=name,
                description=description,
                is_system=is_system,
            )
            session.add(group)
            await session.flush()
            await self._audit(
                session,
                _AuditAction.GROUP_CREATED,
                outcome="success",
                target=name,
                metadata={"group_id": group.id, "system": is_system},
            )
            return group

    async def delete_group(self, group_id: str, *, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            group = await session.get(AuthCapabilityGroup, group_id)
            if group is None:
                raise AuthenticationError("Capability group does not exist")
            if group.id == ADMINISTRATORS_GROUP_ID or group.is_system:
                raise ProtectedAdministratorError("The built-in Administrators group cannot be deleted")
            await self._audit(session, _AuditAction.GROUP_DELETED, outcome="success", target=group.name, metadata={"group_id": group.id})
            await session.delete(group)

    async def assign_group_capability(self, group_id: str, capability_id: str, *, protect_system: bool = False, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            group = await session.get(AuthCapabilityGroup, group_id)
            capability = await session.get(AuthCapability, capability_id)
            if group is None:
                raise AuthenticationError("Capability group does not exist")
            if protect_system and (group.is_system or group.id == ADMINISTRATORS_GROUP_ID):
                raise ProtectedAdministratorError("Built-in groups cannot be modified")
            if capability is None or capability_id not in self._capability_registry:
                raise AuthError("Unrecognized capability")
            await session.refresh(group, attribute_names=["capabilities"])
            if capability not in group.capabilities:
                group.capabilities.append(capability)
            await self._audit(
                session,
                _AuditAction.CAPABILITY_ASSIGNED,
                outcome="success",
                target=group.name,
                metadata={"group_id": group.id, "capability": capability_id},
            )

    async def remove_group_capability(self, group_id: str, capability_id: str, *, protect_system: bool = False, actor: AuthContext | None = None) -> None:
        async with self._security_transaction(actor=actor, administrator=actor is not None) as session:
            group = await session.get(AuthCapabilityGroup, group_id)
            capability = await session.get(AuthCapability, capability_id)
            if group is None or capability is None:
                raise AuthenticationError("Capability group or capability does not exist")
            if protect_system and (group.is_system or group.id == ADMINISTRATORS_GROUP_ID):
                raise ProtectedAdministratorError("Built-in groups cannot be modified")
            if capability_id not in self._capability_registry:
                raise AuthError("Unrecognized capability")
            await session.refresh(group, attribute_names=["capabilities"])
            if capability in group.capabilities:
                group.capabilities.remove(capability)
            await self._audit(
                session,
                _AuditAction.CAPABILITY_ASSIGNED,
                outcome="success",
                target=group.name,
                metadata={"group_id": group.id, "capability": capability_id, "action": "remove"},
            )

    async def set_token_capabilities(
        self,
        token_id: str,
        capabilities: set[str] | list[str],
        *,
        actor: AuthContext | None = None,
        administrator: bool = False,
    ) -> None:
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            token = await session.get(AuthAccessToken, token_id)
            if actor is not None and (token is None or (not administrator and token.user_id != actor.user_id)):
                raise AuthorizationError("Resource is not available")
            if token is None:
                raise AuthError("Access token does not exist")
            if actor is not None and (token.revoked_at is not None or (token.expires_at is not None and _as_utc(token.expires_at) <= utcnow())):
                raise CredentialSafetyError("Expired or revoked tokens cannot be modified")
            user = await session.get(AuthUser, token.user_id)
            if user is None:
                raise AuthError("Token owner does not exist")
            assigned = set(capabilities)
            unknown = assigned - set(self._capability_registry)
            if unknown:
                raise AuthError("Unrecognized capabilities cannot be assigned")
            owner_caps = await self._user_capabilities(session, user)
            exceeding = assigned - owner_caps
            if exceeding:
                raise AuthError("Token capabilities cannot exceed the owner's current effective capabilities")
            await session.execute(token_capability.delete().where(token_capability.c.token_id == token_id))
            for capability_id in assigned:
                capability = await session.get(AuthCapability, capability_id)
                if capability is not None:
                    await session.execute(
                        token_capability.insert().values(
                            token_id=token_id,
                            capability_id=capability_id,
                        )
                    )
            await self._audit(
                session,
                _AuditAction.CAPABILITY_ASSIGNED,
                outcome="success",
                target=token_id,
                metadata={"capabilities": sorted(assigned)},
            )

    async def inspect_access_token(self, token_id: str) -> dict[str, Any] | None:
        async with self.storage.session() as session:
            token = await session.get(AuthAccessToken, token_id)
            if token is None:
                return None
            capabilities_result = await session.execute(
                select(AuthCapability.id)
                .join(
                    token_capability,
                    AuthCapability.id == token_capability.c.capability_id,
                )
                .where(token_capability.c.token_id == token.id)
            )
            return {
                "id": token.id,
                "user_id": token.user_id,
                "name": token.name,
                "created_at": token.created_at,
                "expires_at": token.expires_at,
                "last_used_at": token.last_used_at,
                "revoked_at": token.revoked_at,
                "capabilities": sorted(capabilities_result.scalars().all()),
            }

    async def _managed_token(self, session: AsyncSession, token_id: str, actor: AuthContext, administrator: bool) -> AuthAccessToken:
        token = await session.get(AuthAccessToken, token_id)
        if token is None or (not administrator and token.user_id != actor.user_id):
            raise AuthorizationError("Resource is not available")
        return token

    @staticmethod
    def _require_active_token(token: AuthAccessToken) -> None:
        if token.revoked_at is not None or (token.expires_at is not None and _as_utc(token.expires_at) <= utcnow()):
            raise CredentialSafetyError("Expired or revoked tokens cannot be modified")

    async def update_access_token(
        self,
        token_id: str,
        *,
        actor: AuthContext,
        administrator: bool,
        name: str | None = None,
        expires_at: datetime | None = None,
        set_expiration: bool = False,
    ) -> None:
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            token = await self._managed_token(session, token_id, actor, administrator)
            self._require_active_token(token)
            if name is not None:
                token.name = name
            if set_expiration:
                if expires_at is not None and _as_utc(expires_at) <= utcnow():
                    raise CredentialSafetyError("Expiration must be in the future")
                token.expires_at = expires_at
            await self._audit(
                session,
                _AuditAction.TOKEN_MODIFIED,
                outcome="success",
                target=token_id,
                metadata={"name": name, "expiration_changed": set_expiration, "expires_at": expires_at.isoformat() if expires_at else None},
            )

    async def list_managed_tokens(
        self,
        actor: AuthContext,
        *,
        administrator: bool,
        username: str | None = None,
        token_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.require_management_identity(actor, administrator=administrator)
        async with self.storage.session() as session:
            query = select(AuthAccessToken, AuthUser).join(AuthUser, AuthUser.id == AuthAccessToken.user_id)
            if not administrator:
                query = query.where(AuthAccessToken.user_id == actor.user_id)
            if username is not None:
                query = query.where(AuthUser.username == username)
            if token_id is not None:
                query = query.where(AuthAccessToken.id == token_id)
            rows = (await session.execute(query.order_by(AuthAccessToken.created_at))).all()
            results = []
            now = utcnow()
            for token, owner in rows:
                assigned = set((await session.scalars(select(token_capability.c.capability_id).where(token_capability.c.token_id == token.id))).all())
                owner_caps = await self._user_capabilities(session, owner)
                expired = token.expires_at is not None and _as_utc(token.expires_at) <= now
                valid = owner.enabled and not expired and token.revoked_at is None
                results.append(
                    {
                        "id": token.id,
                        "user_id": owner.id,
                        "username": owner.username,
                        "name": token.name,
                        "created_at": _as_utc(token.created_at).isoformat(),
                        "expires_at": _as_utc(token.expires_at).isoformat() if token.expires_at else None,
                        "last_used_at": _as_utc(token.last_used_at).isoformat() if token.last_used_at else None,
                        "revoked_at": _as_utc(token.revoked_at).isoformat() if token.revoked_at else None,
                        "owner_enabled": owner.enabled,
                        "expired": expired,
                        "valid": valid,
                        "capabilities": sorted(assigned),
                        "effective_capabilities": sorted(assigned & owner_caps) if valid else [],
                    }
                )
            return results

    async def inspect_session(self, session_id: str) -> dict[str, Any] | None:
        async with self.storage.session() as session:
            interactive = await session.get(AuthSession, session_id)
            if interactive is None:
                return None
            return {
                "id": interactive.id,
                "user_id": interactive.user_id,
                "created_at": interactive.created_at,
                "expires_at": interactive.expires_at,
                "last_activity_at": interactive.last_activity_at,
                "revoked_at": interactive.revoked_at,
            }

    async def list_managed_sessions(
        self,
        actor: AuthContext,
        *,
        administrator: bool,
        username: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        self.require_management_identity(actor, administrator=administrator)
        async with self.storage.session() as session:
            query = select(AuthSession, AuthUser).join(AuthUser, AuthUser.id == AuthSession.user_id)
            if not administrator:
                query = query.where(AuthSession.user_id == actor.user_id)
            if username is not None:
                query = query.where(AuthUser.username == username)
            if session_id is not None:
                query = query.where(AuthSession.id == session_id)
            rows = (await session.execute(query.order_by(AuthSession.created_at))).all()
            now = utcnow()
            results = []
            for interactive, owner in rows:
                idle_deadline = _as_utc(interactive.last_activity_at) + timedelta(seconds=self._session_idle_timeout) if self._session_idle_timeout else None
                absolute = _as_utc(interactive.expires_at) if interactive.expires_at else None
                expired = (absolute is not None and absolute <= now) or (idle_deadline is not None and idle_deadline <= now)
                results.append(
                    {
                        "id": interactive.id,
                        "user_id": owner.id,
                        "username": owner.username,
                        "created_at": _as_utc(interactive.created_at).isoformat(),
                        "last_activity_at": _as_utc(interactive.last_activity_at).isoformat(),
                        "expires_at": absolute.isoformat() if absolute else None,
                        "idle_expires_at": idle_deadline.isoformat() if idle_deadline else None,
                        "revoked_at": _as_utc(interactive.revoked_at).isoformat() if interactive.revoked_at else None,
                        "expired": expired,
                        "owner_enabled": owner.enabled,
                        "valid": owner.enabled and not expired and interactive.revoked_at is None,
                        "current": interactive.id == actor.credential_id,
                    }
                )
            return results

    async def revoke_managed_sessions(
        self,
        actor: AuthContext,
        *,
        administrator: bool,
        user_id: str | None = None,
        others_only: bool = False,
    ) -> int:
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            if administrator:
                if user_id is None:
                    raise CredentialSafetyError("User identifier is required")
                user = await session.get(AuthUser, user_id)
                if user is None:
                    raise AuthenticationError("User does not exist")
            else:
                if user_id is not None:
                    raise AuthorizationError("Resource is not available")
                user_id = actor.user_id
            if user_id is None:
                raise AuthorizationError("Resource is not available")
            query = update(AuthSession).where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
            if others_only:
                query = query.where(AuthSession.id != actor.credential_id)
            result = await session.execute(query.values(revoked_at=utcnow()))
            if not isinstance(result, CursorResult):
                raise AuthError("Session update did not return a cursor result")
            count = result.rowcount
            await self._audit(session, _AuditAction.SESSION_REVOKED, outcome="success", target=user_id, metadata={"bulk": True, "others_only": others_only, "count": count})
            return count

    async def revoke_all_credentials(self, user_id: str) -> None:
        async with self._security_transaction() as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            now = utcnow()
            await session.execute(__import__("sqlalchemy").update(AuthSession).where(AuthSession.user_id == user.id).where(AuthSession.revoked_at.is_(None)).values(revoked_at=now))
            await session.execute(__import__("sqlalchemy").update(AuthAccessToken).where(AuthAccessToken.user_id == user.id).where(AuthAccessToken.revoked_at.is_(None)).values(revoked_at=now))

    async def login(self, username: str, password: str, *, source: str | None = None) -> tuple[AuthContext, str]:
        """Verify a managed password and issue an interactive session."""
        if not isinstance(username, str) or not isinstance(password, str):
            raise AuthenticationError("Invalid username or password")
        async with self.storage.session() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            user_id = user.id if user is not None and user.enabled else None
            password_hash = user.password_hash if user is not None and user.enabled else None

        verified = await self.verify_password(password, password_hash or _DUMMY_PASSWORD_HASH)
        if user_id is None or password_hash is None or not verified:
            await self._audit(
                self.storage,
                _AuditAction.AUTHENTICATION_FAILED,
                outcome="failure",
                actor=username,
                method="password",
                source=source,
                failure_category="invalid_credentials",
            )
            raise AuthenticationError("Invalid username or password")

        upgraded_hash = await self.hash_password(password) if await self.password_hash_needs_rehash(password_hash) else password_hash
        credential = secrets.token_urlsafe(32)
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        expires_at = None if self._session_max_lifetime == 0 else now + timedelta(seconds=self._session_max_lifetime)
        async with self._security_transaction() as session:
            result = await session.execute(
                update(AuthUser)
                .where(
                    AuthUser.id == user_id,
                    AuthUser.username == username,
                    AuthUser.enabled.is_(True),
                    AuthUser.password_hash == password_hash,
                )
                .values(password_hash=upgraded_hash, last_login_at=now)
            )
            if not _one_row_updated(result):
                raise AuthenticationError("Invalid username or password")
            interactive = AuthSession(
                user_id=user_id,
                credential_hash=credential_hash,
                created_at=now,
                expires_at=expires_at,
                last_activity_at=now,
            )
            session.add(interactive)
            await session.flush()
            await self._audit(
                session,
                _AuditAction.SESSION_CREATED,
                outcome="success",
                actor=f"user:{user_id}",
                target=interactive.id,
                method="password",
                metadata={"actor_user_id": user_id, "actor_username": username},
            )
            await self._audit(
                session,
                _AuditAction.AUTHENTICATION_SUCCEEDED,
                outcome="success",
                actor=f"user:{user_id}",
                method="password",
                source=source,
                metadata={"actor_user_id": user_id, "actor_username": username},
            )
        context = await self.validate_session(credential)
        if context is None:
            raise AuthenticationError("Invalid username or password")
        return context, credential

    async def validate_session(self, credential: str) -> AuthContext | None:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        async with self.storage.session() as session:
            interactive = await session.scalar(select(AuthSession).where(AuthSession.credential_hash == credential_hash))
            if interactive is None or interactive.revoked_at is not None:
                return None
            user = await session.get(AuthUser, interactive.user_id)
            if user is None or not user.enabled:
                return None
            for timestamp in (interactive.expires_at,):
                if timestamp is not None:
                    timestamp = timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)
                    if timestamp <= now:
                        return None
            if self._session_idle_timeout:
                last_activity = interactive.last_activity_at
                last_activity = last_activity if last_activity.tzinfo is not None else last_activity.replace(tzinfo=UTC)
                if last_activity + timedelta(seconds=self._session_idle_timeout) <= now:
                    return None
        return self._runtime_context(user.id, "session", interactive.id)

    async def record_session_activity(self, credential: str) -> bool:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        return await self._record_session_activity(AuthSession.credential_hash == credential_hash)

    async def record_session_activity_by_id(self, session_id: str) -> bool:
        """Record activity for an already authenticated session."""
        return await self._record_session_activity(AuthSession.id == session_id)

    async def _record_session_activity(self, identity: ColumnElement[bool]) -> bool:
        async with self._security_lock:
            runtime = self._runtime
            if runtime is None:
                return False
            now = utcnow()
            statement = (
                update(AuthSession)
                .where(
                    identity,
                    AuthSession.revoked_at.is_(None),
                    or_(AuthSession.expires_at.is_(None), AuthSession.expires_at > now),
                    AuthSession.user_id.in_(select(AuthUser.id).where(AuthUser.enabled.is_(True))),
                )
                .values(last_activity_at=now)
                .returning(AuthSession.id)
            )
            if self._session_idle_timeout:
                statement = statement.where(AuthSession.last_activity_at > now - timedelta(seconds=self._session_idle_timeout))
            try:
                async with self.storage.begin() as session:
                    session_id = (await session.execute(statement)).scalar_one_or_none()
                    if session_id is not None:
                        interactive = runtime.sessions.get(session_id)
                        completed_at = utcnow()
                        if (
                            interactive is None
                            or (interactive.expires_at is not None and _as_utc(interactive.expires_at) <= completed_at)
                            or (self._session_idle_timeout and _as_utc(interactive.last_activity_at) + timedelta(seconds=self._session_idle_timeout) <= completed_at)
                        ):
                            await session.rollback()
                            return False
                if session_id is not None:
                    interactive = runtime.sessions.get(session_id)
                    if interactive is not None:
                        sessions = dict(runtime.sessions)
                        sessions[session_id] = replace(interactive, last_activity_at=now)
                        self._runtime = replace(runtime, sessions=MappingProxyType(sessions))
                        self._published_runtime = self._runtime
                        self._runtime_revision += 1
                return session_id is not None
            except BaseException:
                self._runtime = None
                self._runtime_revision += 1
                self._schedule_runtime_recovery()
                raise

    async def revoke_session(self, session_id: str, *, actor: AuthContext | None = None, administrator: bool = False) -> None:
        async with self._security_transaction(actor=actor, administrator=administrator) as session:
            interactive = await session.get(AuthSession, session_id)
            if actor is not None and (interactive is None or (not administrator and interactive.user_id != actor.user_id)):
                raise AuthorizationError("Resource is not available")
            if interactive is None:
                raise AuthError("Session does not exist")
            if interactive.revoked_at is None:
                interactive.revoked_at = utcnow()
            await self._audit(session, _AuditAction.SESSION_REVOKED, outcome="success", target=session_id)

    async def revoke_session_credential(self, credential: str) -> bool:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        async with self._security_transaction() as session:
            session_id = await session.scalar(select(AuthSession.id).where(AuthSession.credential_hash == credential_hash, AuthSession.revoked_at.is_(None)))
            if session_id is None:
                return False
            result = await session.execute(update(AuthSession).where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
            if not _one_row_updated(result):
                return False
            await self._audit(session, _AuditAction.SESSION_REVOKED, outcome="success", target=session_id)
            return True

    async def revoke_user_sessions(self, user_id: str) -> None:
        async with self._security_transaction() as session:
            user = await session.get(AuthUser, user_id)
            if user is None:
                raise AuthenticationError("User does not exist")
            await session.execute(__import__("sqlalchemy").update(AuthSession).where(AuthSession.user_id == user.id).where(AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow()))

    async def cleanup_expired_sessions(self) -> int:
        now = utcnow()
        def cutoff(seconds: int) -> datetime | None:
            try:
                return now - timedelta(seconds=seconds)
            except OverflowError:
                return None

        retained_until = cutoff(self._session_retention)
        if retained_until is None:
            return 0
        expired = [AuthSession.expires_at <= retained_until]
        if self._session_idle_timeout:
            idle_cutoff = cutoff(self._session_retention + self._session_idle_timeout)
            if idle_cutoff is not None:
                expired.append(AuthSession.last_activity_at <= idle_cutoff)
        eligible = or_(
            AuthSession.revoked_at <= retained_until,
            and_(AuthSession.revoked_at.is_(None), or_(*expired)),
        )
        async with self._security_lock:
            async with self.storage.begin() as session:
                result = await session.execute(delete(AuthSession).where(eligible))
                if not isinstance(result, CursorResult):
                    raise AuthError("Session cleanup did not return a cursor result")
                return result.rowcount

    async def _audit(
        self,
        session_or_storage: Any,
        action: _AuditAction,
        *,
        outcome: str,
        actor: str | None = None,
        target: str | None = None,
        method: str | None = None,
        source: str | None = None,
        failure_category: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        management_actor = _management_actor.get()
        if management_actor is not None and actor in (None, "system"):
            actor = management_actor
            method = method or "session"
        event_metadata = dict(metadata or {})
        actor_info = _management_actor_info.get()
        if actor_info is not None and actor == management_actor:
            for key, value in actor_info.items():
                event_metadata.setdefault(key, value)
        event = {
            "timestamp": utcnow().isoformat(),
            "actor": actor,
            "action": action.value,
            "outcome": outcome,
            "authentication_method": method,
            "target": target,
            "source": source,
            "failure_category": failure_category,
            "metadata": event_metadata,
        }
        audit = getattr(getattr(self.ad, "logging", None), "get_audit", lambda: self.logger)()
        if outcome == "success" and isinstance(session_or_storage, AsyncSession):
            sync_session = session_or_storage.sync_session

            def log_after_commit(_sync_session) -> None:
                audit.info("audit_event %s", repr(event))

            sqlalchemy_event.listen(sync_session, "after_commit", log_after_commit, once=True)
        else:
            audit.info("audit_event %s", repr(event))
