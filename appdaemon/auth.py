import asyncio
import hashlib
import logging
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from threading import BoundedSemaphore
from typing import Any, Awaitable, Callable
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, VerificationError, VerifyMismatchError
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Table, Text, Column, select
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .storage import Base, Storage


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


class PasswordPolicyError(AuthError):
    pass


class AuthConfigurationError(AuthError):
    pass


class ProtectedAdministratorError(AuthError):
    pass


class _AuditAction(str, Enum):
    ADMIN_BOOTSTRAP = "auth.admin.bootstrap"
    ADMIN_PASSWORD_RECOVERY = "auth.admin.password_recovery"
    AUTHENTICATION_SUCCEEDED = "auth.authentication.succeeded"
    AUTHENTICATION_FAILED = "auth.authentication.failed"
    USER_CREATED = "auth.user.created"
    USER_MODIFIED = "auth.user.modified"
    USER_DELETED = "auth.user.deleted"
    USER_ENABLED = "auth.user.enabled"
    USER_DISABLED = "auth.user.disabled"
    PASSWORD_CHANGED = "auth.password.changed"
    PASSWORD_RESET = "auth.password.reset"
    PASSWORD_POLICY_OVERRIDE = "auth.password_policy.override"
    TOKEN_CREATED = "auth.token.created"
    TOKEN_REVOKED = "auth.token.revoked"
    SESSION_CREATED = "auth.session.created"
    SESSION_REVOKED = "auth.session.revoked"
    GROUP_CREATED = "auth.group.created"
    GROUP_MODIFIED = "auth.group.modified"
    GROUP_DELETED = "auth.group.deleted"
    MEMBERSHIP_CHANGED = "auth.membership.changed"
    CAPABILITY_ASSIGNED = "auth.capability.assigned"
    AUTHORIZATION_DENIED = "auth.authorization.denied"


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

    groups: Mapped[list["AuthCapabilityGroup"]] = relationship(
        secondary=user_group, back_populates="users", lazy="raise"
    )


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

    users: Mapped[list[AuthUser]] = relationship(
        secondary=user_group, back_populates="groups", lazy="raise"
    )
    capabilities: Mapped[list[AuthCapability]] = relationship(
        secondary=group_capability, lazy="raise"
    )


class AuthAccessToken(Base):
    __tablename__ = "auth_access_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    credential_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    capabilities: Mapped[list[AuthCapability]] = relationship(
        secondary=token_capability
    )


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("auth_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Descriptive aliases for integrations and internal callers.
User = AuthUser
Capability = AuthCapability
CapabilityGroup = AuthCapabilityGroup
AccessToken = AuthAccessToken
Session = AuthSession


Index("ix_auth_users_enabled_username", AuthUser.enabled, AuthUser.username)
Index("ix_auth_tokens_expiration", AuthAccessToken.expires_at, AuthAccessToken.revoked_at)
Index("ix_auth_sessions_expiration", AuthSession.expires_at, AuthSession.revoked_at)


INITIAL_CAPABILITIES = {
    "auth.manage": ("Authentication administration", "Authentication and authorization administration"),
    "state.read": ("State read", "Entity state retrieval and subscriptions"),
    "event.listen": ("Event listen", "Event subscriptions"),
    "service.call": ("Service call", "Service invocation"),
    "logs.read": ("Log read", "AppDaemon log access, including audit records"),
}

ADMINISTRATORS_GROUP_ID = "00000000-0000-4000-8000-000000000001"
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
            self.storage = ad.storage
            self.ad = ad
        else:
            self.storage = storage
            self.ad = None
        self.config = config
        self.logger = logger or logging.getLogger("AppDaemon.Auth")
        self.loop = loop
        self.runtime_lifecycle = runtime_lifecycle
        self._lifecycle_lock = None
        self._hash_semaphore = BoundedSemaphore(4)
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
        self._allow_legacy_password = bool(
            getattr(config, "allow_legacy_password", False)
            if config is not None
            else False
        )
        self._capability_registry: dict[str, tuple[str, str]] = dict(INITIAL_CAPABILITIES)
        self._common_passwords = {
            "password", "password1", "password12", "password123", "123456", "123456789",
            "12345678", "1234567890", "qwerty", "qwerty123", "letmein", "welcome",
            "welcome1", "admin", "administrator", "admin123", "changeme", "iloveyou",
            "monkey", "dragon", "football", "baseball", "master", "sunshine",
            "princess", "login", "abc123", "111111", "000000", "aa123456",
            "654321", "666666", "121212", "0000000", "lovely", "freedom",
            "whatever", "donald", "batman", "trustno1", "hello", "charlie",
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
        if self.runtime_lifecycle:
            self._acquire_runtime_lifecycle_lock()
        mode = getattr(self.config, "mode", None) if self.config is not None else None
        if mode in {"managed", "managed_legacy"}:
            raise AuthConfigurationError(
                "Managed authentication is not active in Phase 1; configure it only after HTTP/stream integration."
            )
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

    def register_capability(self, capability_id: str, name: str, description: str) -> None:
        if not capability_id or not capability_id.strip():
            raise AuthConfigurationError("Capability identifiers must not be empty")
        self._capability_registry[capability_id] = (name, description)

    async def synchronize_capabilities(self) -> None:
        async with self.storage.begin() as session:
            for capability_id, (name, description) in self._capability_registry.items():
                existing = await session.get(AuthCapability, capability_id)
                if existing is None:
                    session.add(AuthCapability(id=capability_id, name=name, description=description))
                elif existing.name != name or existing.description != description:
                    existing.name = name
                    existing.description = description

    def get_password_policy(self) -> PasswordPolicy:
        return self._password_policy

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
                        raise AuthConfigurationError(
                            "Timed out waiting for an offline authentication operation to finish"
                        )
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
                    raise AuthConfigurationError(
                        "Timed out waiting for an offline authentication operation to finish"
                    )
                time.sleep(0.05)

    async def dispose(self) -> None:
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

        return await asyncio.to_thread(_hash)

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

        return await asyncio.to_thread(_verify)

    async def password_hash_needs_rehash(self, encoded: str) -> bool:
        return await asyncio.to_thread(self._password_hasher.check_needs_rehash, encoded)

    async def create_user(
        self,
        username: str,
        display_name: str,
        *,
        password: str | None = None,
        force_password_policy: bool = False,
        actor_can_override: bool = False,
        enabled: bool = True,
    ) -> AuthUser:
        if not isinstance(username, str) or username == "" or username.strip() != username:
            raise CredentialSafetyError("Username must be a non-empty string without surrounding whitespace")
        async with self.storage.begin() as session:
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
                metadata={"passwordless": password is None},
            )
            return user

    async def set_password(
        self,
        username: str,
        password: str,
        *,
        force: bool = False,
        actor_can_override: bool = False,
        recovery: bool = False,
    ) -> AuthUser:
        self.validate_password(password, force=force, actor_can_override=actor_can_override)
        password_hash = await self.hash_password(password)
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            user.password_hash = password_hash
            user.modified_at = utcnow()
            await session.execute(
                __import__("sqlalchemy").update(AuthSession)
                .where(AuthSession.user_id == user.id)
                .where(AuthSession.revoked_at.is_(None))
                .values(revoked_at=utcnow())
            )
            action = _AuditAction.PASSWORD_RESET if recovery else _AuditAction.PASSWORD_CHANGED
            await self._audit(
                session,
                action,
                outcome="success",
                actor="system",
                target=username,
                metadata={"policy_override": force},
            )
            await session.flush()
            return user

    async def authenticate_password(self, username: str, password: str, *, source: str | None = None) -> AuthContext:
        async with self.storage.session() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if (
                user is None
                or not user.enabled
                or user.password_hash is None
                or not await self.verify_password(password, user.password_hash)
            ):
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
            if await self.password_hash_needs_rehash(user.password_hash):
                upgraded = await self.hash_password(password)
                async with self.storage.begin() as upgrade_session:
                    stored = await upgrade_session.get(AuthUser, user.id)
                    if stored is not None:
                        stored.password_hash = upgraded
            async with self.storage.begin() as success_session:
                stored = await success_session.get(AuthUser, user.id)
                stored.last_login_at = utcnow()
            capabilities = await self.get_user_capabilities(user.id)

        await self._audit(
            self.storage,
            _AuditAction.AUTHENTICATION_SUCCEEDED,
            outcome="success",
            actor=username,
            target=username,
            method="password",
            source=source,
        )
        async def validate_current_password_context() -> AuthContext | None:
            async with self.storage.session() as session:
                stored = await session.get(AuthUser, user.id)
                if stored is None or not stored.enabled:
                    return None
                current_caps = await self.get_user_capabilities(stored.id)
                return AuthContext(
                    principal=f"user:{stored.username}",
                    user_id=stored.id,
                    method="password",
                    effective_capabilities=frozenset(current_caps),
                    current_validator=validate_current_password_context,
                )

        return AuthContext(
            principal=f"user:{username}",
            user_id=user.id,
            credential_id=None,
            method="password",
            effective_capabilities=frozenset(capabilities),
            current_validator=validate_current_password_context,
        )

    async def get_user_capabilities(self, user_id: str) -> set[str]:
        async with self.storage.session() as session:
            user = await session.get(AuthUser, user_id)
            if user is None or not user.enabled:
                return set()
            await session.refresh(user)
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is not None:
                await session.refresh(admin, attribute_names=["users"])
                if user in admin.users:
                    return set(self._capability_registry)
            result = await session.execute(
                select(AuthCapability.id)
                .join(group_capability, AuthCapability.id == group_capability.c.capability_id)
                .join(user_group, group_capability.c.group_id == user_group.c.group_id)
                .where(user_group.c.user_id == user_id)
            )
            return set(result.scalars().all())

    async def add_user_to_group(self, username: str, group_name: str) -> None:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            group = await session.scalar(select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == group_name))
            if user is None or group is None:
                raise AuthError("User or capability group does not exist")
            await session.refresh(user, attribute_names=["groups"])
            await session.refresh(group, attribute_names=["users"])
            if group not in user.groups:
                user.groups.append(group)
            await self._audit(
                session,
                _AuditAction.MEMBERSHIP_CHANGED,
                outcome="success",
                actor="system",
                target=username,
                metadata={"group": group_name, "action": "add"},
            )

    async def remove_user_from_group(self, username: str, group_name: str) -> None:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            group = await session.scalar(select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == group_name))
            if user is None or group is None:
                raise AuthError("User or capability group does not exist")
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
                target=username,
                metadata={"group": group_name, "action": "remove"},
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

    async def disable_user(self, username: str) -> AuthUser:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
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
            await session.execute(
                __import__("sqlalchemy").update(AuthSession)
                .where(AuthSession.user_id == user.id)
                .where(AuthSession.revoked_at.is_(None))
                .values(revoked_at=utcnow())
            )
            await self._audit(session, _AuditAction.USER_DISABLED, outcome="success", target=username)
            return user

    async def enable_user(self, username: str) -> AuthUser:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            user.enabled = True
            await self._audit(session, _AuditAction.USER_ENABLED, outcome="success", target=username)
            return user

    async def delete_user(self, username: str) -> None:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            await session.refresh(user, attribute_names=["groups"])
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is not None:
                await session.refresh(admin, attribute_names=["users"])
                if user in admin.users:
                    await self._enforce_last_administrator(session, removing_user_id=user.id)
            await self._audit(session, _AuditAction.USER_DELETED, outcome="success", target=username)
            await session.delete(user)

    async def bootstrap_administrator(
        self,
        username: str,
        password: str,
        *,
        display_name: str = "Administrator",
        force: bool = False,
    ) -> AuthUser:
        async with self.storage.begin() as session:
            existing = await session.scalar(select(AuthUser).limit(1))
            if existing is not None:
                raise AuthError("Authentication has already been provisioned")
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is None:
                raise AuthError("Administrators group is not initialized")
        self.validate_password(password, force=force, actor_can_override=True)
        user = await self.create_user(
            username,
            display_name,
            password=password,
            force_password_policy=force,
            actor_can_override=True,
        )
        await self.add_user_to_group(username, "Administrators")
        async with self.storage.begin() as session:
            await self._audit(
                session,
                _AuditAction.ADMIN_BOOTSTRAP,
                outcome="success",
                actor=username,
                target=username,
                method="offline",
                metadata={"password_policy_override": force},
            )
        return user

    async def create_access_token(
        self,
        username: str,
        name: str,
        *,
        expires_at: datetime | None = None,
        capabilities: set[str] | list[str] | None = None,
    ) -> tuple[AuthAccessToken, str]:
        credential = "ad_at_" + secrets.token_urlsafe(32)
        credential_hash = hashlib.sha256(credential.encode("ascii")).hexdigest()
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            owner_caps = await self.get_user_capabilities(user.id)
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is not None:
                await session.refresh(admin, attribute_names=["users"])
                if user in admin.users:
                    owner_caps = await self._non_administrator_owner_capabilities(session, user.id)
            assigned = set(capabilities or ())
            unknown = assigned - set(self._capability_registry)
            if unknown:
                raise AuthError("Unrecognized capabilities cannot be assigned")
            exceeding = assigned - owner_caps
            if exceeding:
                raise AuthError(
                    "Token capabilities cannot exceed the owner's current effective capabilities"
                )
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
                actor=username,
                target=name,
                metadata={"expires": expires_at.isoformat() if expires_at else None},
            )
            return token, credential

    async def _non_administrator_owner_capabilities(self, session, user_id: str) -> set[str]:
        result = await session.execute(
            select(AuthCapability.id)
            .join(group_capability, AuthCapability.id == group_capability.c.capability_id)
            .join(user_group, group_capability.c.group_id == user_group.c.group_id)
            .where(user_group.c.user_id == user_id)
            .where(user_group.c.group_id != ADMINISTRATORS_GROUP_ID)
        )
        return set(result.scalars().all())

    async def validate_access_token(self, credential: str) -> AuthContext | None:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        async with self.storage.session() as session:
            token = await session.scalar(
                select(AuthAccessToken).where(AuthAccessToken.credential_hash == credential_hash)
            )
            if token is None or token.revoked_at is not None:
                return None
            if token.expires_at is not None:
                expires = token.expires_at
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=UTC)
                if expires <= now:
                    return None
            user = await session.get(AuthUser, token.user_id)
            if user is None or not user.enabled:
                return None
            assigned_result = await session.execute(
                select(AuthCapability.id).join(
                    token_capability,
                    AuthCapability.id == token_capability.c.capability_id,
                ).where(token_capability.c.token_id == token.id)
            )
            assigned = set(assigned_result.scalars().all()) & set(self._capability_registry)
            owner_caps = await self.get_user_capabilities(user.id)
            if user.id:
                await session.refresh(user, attribute_names=["groups"])
                admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
                if admin is not None:
                    await session.refresh(admin, attribute_names=["users"])
                    if user in admin.users:
                        owner_caps = await self._non_administrator_owner_capabilities(session, user.id)
            effective = assigned & owner_caps
        async with self.storage.begin() as session:
            stored = await session.get(AuthAccessToken, token.id)
            if stored is not None:
                stored.last_used_at = now
        return AuthContext(
            principal=f"user:{user.username}",
            user_id=user.id,
            credential_id=token.id,
            method="access_token",
            effective_capabilities=frozenset(effective),
            current_validator=lambda: self.validate_access_token(credential),
        )

    async def revoke_access_token(self, token_id: str) -> None:
        async with self.storage.begin() as session:
            token = await session.get(AuthAccessToken, token_id)
            if token is None:
                raise AuthError("Access token does not exist")
            token.revoked_at = utcnow()
            await self._audit(session, _AuditAction.TOKEN_REVOKED, outcome="success", target=token_id)

    async def create_group(
        self,
        name: str,
        description: str,
        *,
        is_system: bool = False,
    ) -> AuthCapabilityGroup:
        async with self.storage.begin() as session:
            existing = await session.scalar(
                select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == name)
            )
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
                metadata={"system": is_system},
            )
            return group

    async def delete_group(self, name: str) -> None:
        async with self.storage.begin() as session:
            group = await session.scalar(
                select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == name)
            )
            if group is None:
                raise AuthError("Capability group does not exist")
            if group.id == ADMINISTRATORS_GROUP_ID or group.is_system:
                raise ProtectedAdministratorError("The built-in Administrators group cannot be deleted")
            await self._audit(session, _AuditAction.GROUP_DELETED, outcome="success", target=name)
            await session.delete(group)

    async def assign_group_capability(self, group_name: str, capability_id: str) -> None:
        async with self.storage.begin() as session:
            group = await session.scalar(
                select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == group_name)
            )
            capability = await session.get(AuthCapability, capability_id)
            if group is None:
                raise AuthError("Capability group does not exist")
            if capability is None or capability_id not in self._capability_registry:
                raise AuthError("Unrecognized capability")
            await session.refresh(group, attribute_names=["capabilities"])
            if capability not in group.capabilities:
                group.capabilities.append(capability)
            await self._audit(
                session,
                _AuditAction.CAPABILITY_ASSIGNED,
                outcome="success",
                target=group_name,
                metadata={"capability": capability_id},
            )

    async def remove_group_capability(self, group_name: str, capability_id: str) -> None:
        async with self.storage.begin() as session:
            group = await session.scalar(
                select(AuthCapabilityGroup).where(AuthCapabilityGroup.name == group_name)
            )
            capability = await session.get(AuthCapability, capability_id)
            if group is None or capability is None:
                raise AuthError("Capability group or capability does not exist")
            await session.refresh(group, attribute_names=["capabilities"])
            if capability in group.capabilities:
                group.capabilities.remove(capability)
            await self._audit(
                session,
                _AuditAction.CAPABILITY_ASSIGNED,
                outcome="success",
                target=group_name,
                metadata={"capability": capability_id, "action": "remove"},
            )

    async def set_token_capabilities(self, token_id: str, capabilities: set[str] | list[str]) -> None:
        async with self.storage.begin() as session:
            token = await session.get(AuthAccessToken, token_id)
            if token is None:
                raise AuthError("Access token does not exist")
            user = await session.get(AuthUser, token.user_id)
            if user is None:
                raise AuthError("Token owner does not exist")
            assigned = set(capabilities)
            unknown = assigned - set(self._capability_registry)
            if unknown:
                raise AuthError("Unrecognized capabilities cannot be assigned")
            owner_caps = await self.get_user_capabilities(user.id)
            admin = await session.get(AuthCapabilityGroup, ADMINISTRATORS_GROUP_ID)
            if admin is not None:
                await session.refresh(admin, attribute_names=["users"])
                if user in admin.users:
                    owner_caps = await self._non_administrator_owner_capabilities(session, user.id)
            exceeding = assigned - owner_caps
            if exceeding:
                raise AuthError(
                    "Token capabilities cannot exceed the owner's current effective capabilities"
                )
            await session.execute(
                token_capability.delete().where(token_capability.c.token_id == token_id)
            )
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
                select(AuthCapability.id).join(
                    token_capability,
                    AuthCapability.id == token_capability.c.capability_id,
                ).where(token_capability.c.token_id == token.id)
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

    async def revoke_all_credentials(self, username: str) -> None:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            now = utcnow()
            await session.execute(
                __import__("sqlalchemy").update(AuthSession)
                .where(AuthSession.user_id == user.id)
                .where(AuthSession.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            await session.execute(
                __import__("sqlalchemy").update(AuthAccessToken)
                .where(AuthAccessToken.user_id == user.id)
                .where(AuthAccessToken.revoked_at.is_(None))
                .values(revoked_at=now)
            )

    async def create_session(self, username: str) -> tuple[AuthSession, str]:
        credential = secrets.token_urlsafe(32)
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        expires_at = None if self._session_max_lifetime == 0 else now + timedelta(seconds=self._session_max_lifetime)
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None or not user.enabled:
                raise AuthenticationError("User is not available for interactive authentication")
            if user.password_hash is None:
                raise AuthenticationError("Passwordless accounts cannot create password sessions")
            interactive = AuthSession(
                user_id=user.id,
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
                actor=username,
                target=interactive.id,
                method="password",
            )
            return interactive, credential

    async def validate_session(self, credential: str) -> AuthContext | None:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        async with self.storage.session() as session:
            interactive = await session.scalar(
                select(AuthSession).where(AuthSession.credential_hash == credential_hash)
            )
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
            capabilities = await self.get_user_capabilities(user.id)
        return AuthContext(
            principal=f"user:{user.username}",
            user_id=user.id,
            credential_id=interactive.id,
            method="session",
            effective_capabilities=frozenset(capabilities),
            current_validator=lambda: self.validate_session(credential),
        )

    async def record_session_activity(self, credential: str) -> bool:
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        now = utcnow()
        async with self.storage.begin() as session:
            interactive = await session.scalar(
                select(AuthSession).where(AuthSession.credential_hash == credential_hash)
            )
            if interactive is None or interactive.revoked_at is not None:
                return False
            last_activity = interactive.last_activity_at
            last_activity = last_activity if last_activity.tzinfo is not None else last_activity.replace(tzinfo=UTC)
            if now - last_activity >= timedelta(seconds=60):
                interactive.last_activity_at = now
            return True

    async def revoke_session(self, session_id: str) -> None:
        async with self.storage.begin() as session:
            interactive = await session.get(AuthSession, session_id)
            if interactive is None:
                raise AuthError("Session does not exist")
            interactive.revoked_at = utcnow()
            await self._audit(session, _AuditAction.SESSION_REVOKED, outcome="success", target=session_id)

    async def revoke_user_sessions(self, username: str) -> None:
        async with self.storage.begin() as session:
            user = await session.scalar(select(AuthUser).where(AuthUser.username == username))
            if user is None:
                raise AuthenticationError("User does not exist")
            await session.execute(
                __import__("sqlalchemy").update(AuthSession)
                .where(AuthSession.user_id == user.id)
                .where(AuthSession.revoked_at.is_(None))
                .values(revoked_at=utcnow())
            )

    async def cleanup_expired_sessions(self) -> int:
        now = utcnow()
        async with self.storage.begin() as session:
            candidates = (await session.execute(select(AuthSession))).scalars().all()
            expired = []
            idle_cutoff = (
                now - timedelta(seconds=self._session_idle_timeout)
                if self._session_idle_timeout
                else None
            )
            for interactive in candidates:
                absolute_expired = interactive.expires_at is not None and (
                    interactive.expires_at if interactive.expires_at.tzinfo is not None
                    else interactive.expires_at.replace(tzinfo=UTC)
                ) <= now
                idle_expired = idle_cutoff is not None and (
                    interactive.last_activity_at if interactive.last_activity_at.tzinfo is not None
                    else interactive.last_activity_at.replace(tzinfo=UTC)
                ) < idle_cutoff
                if absolute_expired or idle_expired or interactive.revoked_at is not None:
                    expired.append(interactive)
            for interactive in expired:
                await session.delete(interactive)
            return len(expired)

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
        event = {
            "timestamp": utcnow().isoformat(),
            "actor": actor,
            "action": action.value,
            "outcome": outcome,
            "authentication_method": method,
            "target": target,
            "source": source,
            "failure_category": failure_category,
            "metadata": metadata or {},
        }
        audit = getattr(getattr(self.ad, "logging", None), "get_audit", lambda: self.logger)()
        if outcome == "success" and hasattr(session_or_storage, "sync_session"):
            sync_session = session_or_storage.sync_session

            def log_after_commit(_sync_session) -> None:
                audit.info("audit_event %s", repr(event))

            sqlalchemy_event.listen(sync_session, "after_commit", log_after_commit, once=True)
        else:
            audit.info("audit_event %s", repr(event))
