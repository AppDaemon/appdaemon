"""Authentication management stream operations."""

from datetime import datetime
from typing import Any

from appdaemon.auth import (
    AuthError,
    AuthenticationError,
    AuthorizationError,
    CredentialSafetyError,
    PasswordPolicyError,
    ProtectedAdministratorError,
    _AuditAction,
    _management_actor,
)


class ManagementError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


OPERATIONS = {
    "user.list",
    "user.get",
    "user.create",
    "user.update",
    "user.enable",
    "user.disable",
    "user.delete",
    "capability.list",
    "group.list",
    "group.get",
    "group.create",
    "group.update",
    "group.delete",
    "group.capability.add",
    "group.capability.remove",
    "user.group.add",
    "user.group.remove",
    "password_policy.get",
    "account.get",
    "self.password_policy.get",
    "self.token.list",
    "self.token.get",
    "self.token.create",
    "self.token.update",
    "self.token.capabilities.set",
    "self.token.expiration.set",
    "self.token.revoke",
    "token.list",
    "token.get",
    "token.create",
    "token.update",
    "token.capabilities.set",
    "token.expiration.set",
    "token.revoke",
    "self.session.list",
    "self.session.get",
    "self.session.revoke",
    "self.session.revoke_all",
    "self.session.revoke_others",
    "session.list",
    "session.get",
    "session.revoke",
    "session.revoke_all",
    "self.password.change",
    "password.reset",
}

SELF_OPERATIONS = frozenset(
    {
        "account.get",
        "self.password_policy.get",
        "self.token.list",
        "self.token.get",
        "self.token.create",
        "self.token.update",
        "self.token.capabilities.set",
        "self.token.expiration.set",
        "self.token.revoke",
        "self.session.list",
        "self.session.get",
        "self.session.revoke",
        "self.session.revoke_all",
        "self.session.revoke_others",
        "self.password.change",
    }
)


async def audit_denial(auth, context, data: Any, source: str | None, reason: str) -> None:
    operation = data.get("operation") if isinstance(data, dict) else None
    if not isinstance(operation, str) or operation not in OPERATIONS:
        operation = None
    target = (data.get("username") or data.get("group")) if isinstance(data, dict) else None
    if not isinstance(target, str) or len(target) > 255:
        target = None
    await auth._audit(
        auth.storage,
        _AuditAction.MANAGEMENT_REJECTED,
        outcome="failure",
        actor=context.principal if context is not None else None,
        method=context.method if context is not None else None,
        target=target,
        source=source,
        failure_category=reason,
        metadata={"operation": operation},
    )


def _text(data: dict[str, Any], key: str, *, empty: bool = False, limit: int = 255) -> str:
    value = data.get(key)
    if not isinstance(value, str) or len(value) > limit or (not empty and (not value or value.strip() != value)):
        raise ManagementError("invalid_argument", f"Invalid {key}")
    return value


def _expiration(data: dict[str, Any]) -> datetime | None:
    if "expires_at" not in data:
        raise ManagementError("invalid_argument", "Specify expires_at or null")
    value = data["expires_at"]
    if value is None:
        return None
    if not isinstance(value, str):
        raise ManagementError("invalid_argument", "Invalid expiration")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ManagementError("invalid_argument", "Invalid expiration") from error
    if result.tzinfo is None or result.utcoffset() is None:
        raise ManagementError("invalid_argument", "Expiration must include a timezone")
    return result


def _capabilities(data: dict[str, Any]) -> list[str]:
    value = data.get("capabilities")
    if not isinstance(value, list) or not all(isinstance(item, str) and 0 < len(item) <= 128 for item in value):
        raise ManagementError("invalid_argument", "Capabilities must be an explicit array of identifiers")
    return value


def _password(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 4096:
        raise ManagementError("invalid_argument", f"Invalid {key}")
    return value


async def execute(auth, context, data: Any, *, source: str | None = None) -> Any:
    token = _management_actor.set(context.principal)
    target = (data.get("username") or data.get("group")) if isinstance(data, dict) else None
    operation = None
    if not isinstance(target, str) or len(target) > 255:
        target = None
    try:
        if not isinstance(data, dict):
            raise ManagementError("invalid_argument", "Management request must be an object")
        requested_operation = _text(data, "operation")
        if requested_operation not in OPERATIONS:
            raise ManagementError("invalid_argument", "Unknown management operation")
        operation = requested_operation
        personal = operation in SELF_OPERATIONS
        if personal and ("username" in data or "user_id" in data):
            raise ManagementError("invalid_argument", "Personal operations do not accept an owner")
        if operation == "account.get":
            current = auth.require_management_identity(context)
            runtime = auth._runtime
            if runtime is None or current.user_id not in runtime.users:
                raise AuthorizationError("Interactive session is no longer authorized")
            user = await auth.get_user(runtime.users[current.user_id].username)
            user["current_session_id"] = current.credential_id
            user["password_policy"] = auth.get_password_policy().as_dict()
            return user
        if operation == "self.password_policy.get":
            return auth.get_password_policy().as_dict()
        if operation.startswith(("self.token.", "token.")):
            action = operation.removeprefix("self.").removeprefix("token.")
            administrator = not personal
            username = _text(data, "username") if administrator and "username" in data else None
            if action == "list":
                return await auth.list_managed_tokens(context, administrator=administrator, username=username)
            if action == "create":
                if administrator:
                    username = _text(data, "username")
                else:
                    current = auth.require_management_identity(context)
                    runtime = auth._runtime
                    if runtime is None or current.user_id not in runtime.users:
                        raise AuthorizationError("Interactive session is no longer authorized")
                    username = runtime.users[current.user_id].username
                expires = _expiration(data) if "expires_at" in data else None
                created, credential = await auth.create_access_token(
                    username,
                    _text(data, "name"),
                    expires_at=expires,
                    capabilities=_capabilities(data),
                    actor=context,
                    administrator=administrator,
                )
                metadata = await auth.list_managed_tokens(context, administrator=administrator, token_id=created.id)
                return {"token": metadata[0], "credential": credential}
            token_id = _text(data, "token_id", limit=36)
            if action == "get":
                rows = await auth.list_managed_tokens(context, administrator=administrator, token_id=token_id)
                if not rows:
                    raise ManagementError("not_found", "Resource is not available")
                return rows[0]
            if action == "revoke":
                await auth.revoke_access_token(token_id, actor=context, administrator=administrator)
            elif action == "capabilities.set":
                await auth.set_token_capabilities(token_id, _capabilities(data), actor=context, administrator=administrator)
            elif action == "expiration.set":
                await auth.update_access_token(token_id, actor=context, administrator=administrator, expires_at=_expiration(data), set_expiration=True)
            elif action == "update":
                await auth.update_access_token(token_id, actor=context, administrator=administrator, name=_text(data, "name"))
            else:
                raise ManagementError("invalid_argument", "Unsupported token operation")
            rows = await auth.list_managed_tokens(context, administrator=administrator, token_id=token_id)
            return rows[0]
        if operation.startswith(("self.session.", "session.")):
            action = operation.removeprefix("self.").removeprefix("session.")
            administrator = not personal
            username = _text(data, "username") if administrator and "username" in data else None
            if action == "list":
                return await auth.list_managed_sessions(context, administrator=administrator, username=username)
            if action in ("revoke_all", "revoke_others"):
                if administrator and username is None:
                    raise ManagementError("invalid_argument", "Username is required")
                count = await auth.revoke_managed_sessions(context, administrator=administrator, username=username, others_only=action == "revoke_others")
                return {"revoked": count}
            session_id = _text(data, "session_id", limit=36)
            if action == "get":
                rows = await auth.list_managed_sessions(context, administrator=administrator, session_id=session_id)
                if not rows:
                    raise ManagementError("not_found", "Resource is not available")
                return rows[0]
            if action == "revoke":
                await auth.revoke_session(session_id, actor=context, administrator=administrator)
                return {"revoked": session_id}
            raise ManagementError("invalid_argument", "Unsupported session operation")
        if operation == "self.password.change":
            force = data.get("force", False)
            if not isinstance(force, bool):
                raise ManagementError("invalid_argument", "Invalid password policy override")
            current_password, new_password = _password(data, "current_password"), _password(data, "new_password")
            current = auth.require_management_identity(context)
            runtime = auth._runtime
            if runtime is None or current.user_id not in runtime.users:
                raise AuthorizationError("Interactive session is no longer authorized")
            username = runtime.users[current.user_id].username
            if not auth.rate_limiter.admit(source or "<unknown>", username):
                raise ManagementError("rate_limited", "Too many password attempts; try again later")
            try:
                await auth.change_own_password(context, current_password, new_password, force=force)
            finally:
                auth.rate_limiter.release()
            return {"changed": True}
        if operation == "password.reset":
            force = data.get("force", False)
            if not isinstance(force, bool):
                raise ManagementError("invalid_argument", "Invalid password policy override")
            username = _text(data, "username")
            await auth.set_password(username, _password(data, "new_password"), force=force, actor_can_override=True, recovery=True, actor=context)
            return {"reset": username}
        if operation == "user.list":
            return await auth.list_users()
        if operation == "user.get":
            return await auth.get_user(_text(data, "username"))
        if operation == "capability.list":
            return auth.list_capabilities()
        if operation == "group.list":
            return await auth.list_groups()
        if operation == "group.get":
            return await auth.get_group(_text(data, "group"))
        if operation == "password_policy.get":
            return auth.get_password_policy().as_dict()
        if operation == "user.create":
            username = _text(data, "username")
            display_name = _text(data, "display_name")
            if "password" not in data:
                raise ManagementError("invalid_argument", "Specify a password or null for a token-only user")
            password = data.get("password")
            if password is not None and not isinstance(password, str):
                raise ManagementError("invalid_argument", "Password must be a string or null")
            force = data.get("force", False)
            if not isinstance(force, bool) or (force and password is None):
                raise ManagementError("invalid_argument", "Invalid password policy override")
            await auth.create_user(username, display_name, password=password, force_password_policy=force, actor_can_override=True, actor=context)
            return await auth.get_user(username)
        if operation == "user.update":
            username = _text(data, "username")
            await auth.update_user(username, _text(data, "display_name"), actor=context)
            return await auth.get_user(username)
        if operation in ("user.enable", "user.disable", "user.delete"):
            username = _text(data, "username")
            if operation == "user.enable":
                await auth.enable_user(username, actor=context)
            elif operation == "user.disable":
                await auth.disable_user(username, actor=context)
            else:
                await auth.delete_user(username, actor=context)
                return {"deleted": username}
            return await auth.get_user(username)
        if operation == "group.create":
            name = _text(data, "group")
            await auth.create_group(name, _text(data, "description", empty=True, limit=4096), actor=context)
            return await auth.get_group(name)
        if operation == "group.update":
            name = _text(data, "group")
            await auth.update_group(name, _text(data, "description", empty=True, limit=4096), actor=context)
            return await auth.get_group(name)
        if operation == "group.delete":
            name = _text(data, "group")
            await auth.delete_group(name, actor=context)
            return {"deleted": name}
        if operation in ("group.capability.add", "group.capability.remove"):
            name, capability = _text(data, "group"), _text(data, "capability", limit=128)
            if capability not in {entry["id"] for entry in auth.list_capabilities()}:
                raise ManagementError("invalid_argument", "Unrecognized capability")
            if operation.endswith(".add"):
                await auth.assign_group_capability(name, capability, protect_system=True, actor=context)
            else:
                await auth.remove_group_capability(name, capability, protect_system=True, actor=context)
            return await auth.get_group(name)
        if operation in ("user.group.add", "user.group.remove"):
            username, name = _text(data, "username"), _text(data, "group")
            if operation.endswith(".add"):
                await auth.add_user_to_group(username, name, actor=context)
            else:
                await auth.remove_user_from_group(username, name, actor=context)
            return await auth.get_user(username)
        raise ManagementError("invalid_argument", "Unsupported management operation")
    except ManagementError as error:
        await auth._audit(auth.storage, _AuditAction.MANAGEMENT_REJECTED, outcome="failure", target=target, failure_category=error.code, metadata={"operation": operation})
        raise
    except AuthError as error:
        if isinstance(error, AuthorizationError):
            code = "forbidden"
        elif isinstance(error, ProtectedAdministratorError):
            code = "protected_resource"
        elif isinstance(error, AuthenticationError):
            code = "not_found"
        elif isinstance(error, (CredentialSafetyError, PasswordPolicyError)):
            code = "invalid_argument"
        else:
            code = "conflict"
        await auth._audit(auth.storage, _AuditAction.MANAGEMENT_REJECTED, outcome="failure", target=target, failure_category=code, metadata={"operation": operation})
        raise ManagementError(code, str(error)) from error
    finally:
        _management_actor.reset(token)
