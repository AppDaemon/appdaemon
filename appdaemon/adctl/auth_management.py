"""Online authentication management commands."""

import asyncio
import json
from typing import Optional
from uuid import UUID

import typer
from rich.table import Table
from pydantic import ValidationError

from appdaemon.auth import AuthManager
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.stream_client import AuthenticationError, ConnectionError, PermissionDeniedError, RemoteOperationError, TimeoutError
from appdaemon.stream_client import ProtocolError

from .exceptions import InvalidArgumentError
from .presentation import console, print_json, safe_text

user_app = typer.Typer(help="Manage users.", no_args_is_help=True)
group_app = typer.Typer(help="Manage capability groups.", no_args_is_help=True)
capability_app = typer.Typer(help="Inspect available capabilities.", no_args_is_help=True)
user_group_app = typer.Typer(help="Manage user group memberships.", no_args_is_help=True)
group_capability_app = typer.Typer(help="Manage group capabilities.", no_args_is_help=True)
token_app = typer.Typer(help="Manage access tokens.", no_args_is_help=True)
token_capability_app = typer.Typer(help="Manage token capabilities.", no_args_is_help=True)
token_expiration_app = typer.Typer(help="Manage token expiration.", no_args_is_help=True)
session_app = typer.Typer(help="Manage interactive sessions.", no_args_is_help=True)
password_app = typer.Typer(help="Change or reset passwords.", no_args_is_help=True)
account_app = typer.Typer(help="Inspect the current account.", no_args_is_help=True)
user_app.add_typer(user_group_app, name="group")
group_app.add_typer(group_capability_app, name="capability")
token_app.add_typer(token_capability_app, name="capability")
token_app.add_typer(token_expiration_app, name="expiration")


def register(auth_app: typer.Typer) -> None:
    auth_app.add_typer(user_app, name="user")
    auth_app.add_typer(group_app, name="group")
    auth_app.add_typer(capability_app, name="capability")
    auth_app.add_typer(token_app, name="token")
    auth_app.add_typer(session_app, name="session")
    auth_app.add_typer(password_app, name="password")
    auth_app.add_typer(account_app, name="account")


def run(
    ctx: typer.Context,
    operation: str,
    *,
    prompt_new_password: bool = False,
    prompt_current_password: bool = False,
    resolve_current_session: bool = False,
    confirmation: str | None = None,
    **data,
):
    from .cli import prompt_validated_password, redact_stream_error, run_online, secure_password_prompt, stream_connection

    url, password, cookie, options = run_online(ctx)
    if operation in ("token.create", "self.token.create") and options["quiet"]:
        raise InvalidArgumentError("--quiet cannot be used when creating a token")

    async def perform():
        async with stream_connection(url, password, cookie, options) as client:
            user_mutations = {
                "user.update",
                "user.rename",
                "user.enable",
                "user.disable",
                "user.delete",
                "user.group.add",
                "user.group.remove",
                "password.reset",
                "token.create",
                "session.revoke_all",
            }
            group_mutations = {"group.update", "group.rename", "group.delete", "group.capability.add", "group.capability.remove", "user.group.add", "user.group.remove"}
            if operation in user_mutations | group_mutations and "auth_management_uuid_v1" not in client.features:
                raise ProtocolError("Server does not advertise UUID-addressed authentication management")
            for name_key, id_key, lookup, operations in (
                ("username", "user_id", "user.get", user_mutations),
                ("group", "group_id", "group.get", group_mutations),
            ):
                if operation in operations and name_key in data:
                    record = await client.request("auth_manage", {"operation": lookup, name_key: data.pop(name_key)})
                    identifier = record.get("id") if isinstance(record, dict) else None
                    try:
                        if not isinstance(identifier, str) or str(UUID(identifier)) != identifier:
                            raise ValueError
                    except ValueError as error:
                        raise ProtocolError(f"Server returned an invalid {id_key}") from error
                    data[id_key] = identifier
            if confirmation is not None:
                confirm(ctx, confirmation)
            if resolve_current_session:
                account = await client.request("auth_manage", {"operation": "account.get"})
                data["session_id"] = account["current_session_id"]
            if prompt_current_password:
                data["current_password"] = secure_password_prompt("Current password")
            if prompt_new_password:
                policy_operation = "self.password_policy.get" if operation == "self.password.change" else "password_policy.get"
                policy = await client.request("auth_manage", {"operation": policy_operation})
                if not isinstance(policy, dict) or not {"enabled", "min_length", "max_length", "reject_common_passwords"} <= policy.keys():
                    raise ProtocolError("Server returned an invalid password policy")
                try:
                    config = AuthConfig.model_validate({"password_policy": policy})
                except ValidationError as error:
                    raise ProtocolError("Server returned an invalid password policy") from error
                policy_config = config.password_policy
                if policy_config.enabled:
                    typer.echo(
                        f"Password policy: {policy_config.min_length}-{policy_config.max_length} characters; reject common passwords: {policy_config.reject_common_passwords}",
                        err=True,
                    )
                else:
                    typer.echo("Password strength policy is disabled; a non-empty password is still required.", err=True)
                field = "password" if operation == "user.create" else "new_password"
                validator = AuthManager(None, config=config, runtime_lifecycle=False)
                data[field] = prompt_validated_password("New password", validator, force=data.get("force") is True)
            try:
                result = await client.request("auth_manage", {"operation": operation, **data})
            except (ConnectionError, TimeoutError) as error:
                if operation in ("self.password.change", "password.reset", "self.session.revoke", "self.session.revoke_all", "session.revoke", "session.revoke_all"):
                    raise ConnectionError("Connection lost: the operation may or may not have completed. Reauthenticate and verify; do not retry automatically.") from error
                if operation in ("self.token.create", "token.create"):
                    raise ConnectionError("Connection lost: token creation may have completed. Inspect tokens, revoke any unknown token and create a replacement.") from error
                raise
            except (AuthenticationError, PermissionDeniedError, RemoteOperationError) as error:
                if operation in ("self.token.create", "token.create") and not (isinstance(error, RemoteOperationError) and error.code == "unsupported_operation"):
                    typer.echo("Token creation may have completed. Inspect tokens, revoke any unknown token and create a replacement; do not retry automatically.", err=True)
                elif operation in ("self.password.change", "password.reset", "self.session.revoke", "self.session.revoke_all", "session.revoke", "session.revoke_all"):
                    typer.echo("The operation may or may not have completed. Reauthenticate and verify; do not retry automatically.", err=True)
                redacted = redact_stream_error(error, data.get("password"), data.get("current_password"), data.get("new_password"))
                if redacted is not error:
                    raise redacted from None
                raise
            render(result)

    def render(result):
        if operation in ("token.create", "self.token.create"):
            typer.echo("Save this credential now; it cannot be recovered.", err=True)
        if options["json"]:
            print_json(result)
        elif not options["quiet"]:
            if isinstance(result, list) and not result:
                console(options["color"], options["no_color"]).print("No results")
                return
            table = Table()
            if isinstance(result, list):
                columns = {
                    "user.list": ("username", "display_name", "enabled", "has_password", "is_administrator"),
                    "group.list": ("name", "description", "is_system"),
                    "capability.list": ("id", "name", "description"),
                    "token.list": ("id", "username", "name", "valid"),
                    "self.token.list": ("id", "username", "name", "valid"),
                    "session.list": ("id", "username", "valid", "current"),
                    "self.session.list": ("id", "username", "valid", "current"),
                }[operation]
                for column in columns:
                    table.add_column(column, overflow="fold")
                for row in result:
                    table.add_row(*(safe_text(row[key]) for key in columns))
            else:
                table.add_column("Field", overflow="fold")
                table.add_column("Value", overflow="fold")
                for key, value in result.items():
                    rendered = json.dumps(value) if isinstance(value, (list, dict)) else str(value)
                    table.add_row(safe_text(key), safe_text(rendered))
            console(options["color"], options["no_color"]).print(table)

    asyncio.run(perform())


def confirm(ctx: typer.Context, message: str) -> None:
    if not ctx.find_root().obj["yes"]:
        typer.confirm(message, abort=True, err=True)


@user_app.command("list")
def user_list(ctx: typer.Context):
    """List users and their effective permissions."""
    run(ctx, "user.list")


@user_app.command("show")
def user_show(ctx: typer.Context, username: str):
    """Show a user and their groups and capabilities."""
    run(ctx, "user.get", username=username)


@user_app.command("create")
def user_create(
    ctx: typer.Context,
    username: str,
    display_name: str,
    passwordless: bool = typer.Option(False, "--passwordless", help="Create a token-only user."),
    force: bool = typer.Option(False, "--force", help="Override the password strength policy."),
):
    """Create a user, prompting securely for an interactive password unless passwordless."""
    if passwordless and force:
        raise typer.BadParameter("--force requires an interactive password")
    run(ctx, "user.create", username=username, display_name=display_name, password=None, force=force, prompt_new_password=not passwordless)


@user_app.command("update")
def user_update(ctx: typer.Context, username: str, display_name: str):
    """Update a user's display name."""
    run(ctx, "user.update", username=username, display_name=display_name)


@user_app.command("rename")
def user_rename(ctx: typer.Context, selector: str, new_username: str, by_id: bool = typer.Option(False, "--id", help="Treat SELECTOR as a user UUID.")):
    """Rename a user by name, or by UUID with --id."""
    target = {"user_id": selector} if by_id else {"username": selector}
    run(ctx, "user.rename", new_username=new_username, **target)


@user_app.command("enable")
def user_enable(ctx: typer.Context, username: str):
    """Enable a user."""
    run(ctx, "user.enable", username=username)


@user_app.command("disable")
def user_disable(ctx: typer.Context, username: str):
    """Disable a user and revoke interactive sessions."""
    run(ctx, "user.disable", username=username, confirmation=f"Disable {username}?")


@user_app.command("delete")
def user_delete(ctx: typer.Context, username: str):
    """Delete a user."""
    run(ctx, "user.delete", username=username, confirmation=f"Delete {username}?")


@capability_app.command("list")
def capability_list(ctx: typer.Context):
    """List the authoritative capability catalog."""
    run(ctx, "capability.list")


@group_app.command("list")
def group_list(ctx: typer.Context):
    """List capability groups."""
    run(ctx, "group.list")


@group_app.command("show")
def group_show(ctx: typer.Context, group: str):
    """Show a group, its capabilities and members."""
    run(ctx, "group.get", group=group)


@group_app.command("create")
def group_create(ctx: typer.Context, group: str, description: str = typer.Option("", "--description")):
    """Create a capability group."""
    run(ctx, "group.create", group=group, description=description)


@group_app.command("update")
def group_update(ctx: typer.Context, group: str, description: str = typer.Option(..., "--description")):
    """Update a capability group's description."""
    run(ctx, "group.update", group=group, description=description)


@group_app.command("rename")
def group_rename(ctx: typer.Context, selector: str, new_name: str, by_id: bool = typer.Option(False, "--id", help="Treat SELECTOR as a group UUID.")):
    """Rename a capability group by name, or by UUID with --id."""
    target = {"group_id": selector} if by_id else {"group": selector}
    run(ctx, "group.rename", new_name=new_name, **target)


@group_app.command("delete")
def group_delete(ctx: typer.Context, group: str):
    """Delete a capability group."""
    run(ctx, "group.delete", group=group, confirmation=f"Delete group {group}?")


@group_capability_app.command("add")
def group_capability_add(ctx: typer.Context, group: str, capability: str):
    """Assign a capability to a group."""
    run(ctx, "group.capability.add", group=group, capability=capability)


@group_capability_app.command("remove")
def group_capability_remove(ctx: typer.Context, group: str, capability: str):
    """Remove a capability from a group."""
    run(ctx, "group.capability.remove", group=group, capability=capability, confirmation=f"Remove {capability} from {group}?")


@user_group_app.command("add")
def user_group_add(ctx: typer.Context, username: str, group: str):
    """Add a user to a group."""
    run(ctx, "user.group.add", username=username, group=group)


@user_group_app.command("remove")
def user_group_remove(ctx: typer.Context, username: str, group: str):
    """Remove a user from a group."""
    run(ctx, "user.group.remove", username=username, group=group, confirmation=f"Remove {username} from {group}?")


@user_app.command("password-policy")
def user_password_policy(ctx: typer.Context):
    """Show the managed password policy."""
    run(ctx, "password_policy.get")


@account_app.command("show")
def account_show(ctx: typer.Context):
    """Show the current interactive account and session."""
    run(ctx, "account.get")


@token_app.command("list")
def token_list(ctx: typer.Context, user: Optional[str] = typer.Option(None, "--user"), all_users: bool = typer.Option(False, "--all", help="List all users' tokens (administrator).")):
    """List personal tokens, or administrative token records."""
    if user is not None and all_users:
        raise InvalidArgumentError("--user and --all cannot be combined")
    if user:
        run(ctx, "token.list", username=user)
    else:
        run(ctx, "token.list" if all_users else "self.token.list")


@token_app.command("show")
def token_show(ctx: typer.Context, token_id: str, admin: bool = typer.Option(False, "--admin")):
    """Inspect token metadata without revealing its credential."""
    run(ctx, "token.get" if admin else "self.token.get", token_id=token_id)


@token_app.command("create")
def token_create(
    ctx: typer.Context,
    name: str,
    user: Optional[str] = typer.Option(None, "--user", help="Target user (administrator)."),
    capability: Optional[list[str]] = typer.Option(None, "--capability", help="Assign a capability; repeat as needed."),
    expires_at: Optional[str] = typer.Option(None, "--expires-at", help="Future ISO 8601 timestamp with timezone."),
):
    """Create a token and display its credential exactly once."""
    data = {"name": name, "capabilities": capability or []}
    if user is not None:
        data["username"] = user
    if expires_at is not None:
        data["expires_at"] = expires_at
    run(ctx, "token.create" if user else "self.token.create", **data)


@token_app.command("update")
def token_update(ctx: typer.Context, token_id: str, name: str, admin: bool = typer.Option(False, "--admin")):
    """Rename an active token."""
    run(ctx, "token.update" if admin else "self.token.update", token_id=token_id, name=name)


@token_app.command("revoke")
def token_revoke(ctx: typer.Context, token_id: str, admin: bool = typer.Option(False, "--admin")):
    """Revoke a token."""
    confirm(ctx, f"Revoke token {token_id}?")
    run(ctx, "token.revoke" if admin else "self.token.revoke", token_id=token_id)


@token_capability_app.command("set")
def token_capability_set(
    ctx: typer.Context,
    token_id: str,
    capability: Optional[list[str]] = typer.Option(None, "--capability", help="Repeat to assign; omit to clear."),
    admin: bool = typer.Option(False, "--admin"),
):
    """Replace a token's assigned capabilities."""
    run(ctx, "token.capabilities.set" if admin else "self.token.capabilities.set", token_id=token_id, capabilities=capability or [])


@token_expiration_app.command("set")
def token_expiration_set(
    ctx: typer.Context,
    token_id: str,
    expires_at: Optional[str] = typer.Option(None, "--expires-at", help="Future ISO 8601 timestamp with timezone."),
    never: bool = typer.Option(False, "--never", help="Remove expiration from an active token."),
    admin: bool = typer.Option(False, "--admin"),
):
    """Set or remove an active token's expiration."""
    if (expires_at is None) == (not never):
        raise InvalidArgumentError("Specify exactly one of --expires-at or --never")
    run(ctx, "token.expiration.set" if admin else "self.token.expiration.set", token_id=token_id, expires_at=expires_at)


@session_app.command("list")
def session_list(ctx: typer.Context, user: Optional[str] = typer.Option(None, "--user"), all_users: bool = typer.Option(False, "--all", help="List all users' sessions (administrator).")):
    """List stored session records, not connected clients."""
    if user is not None and all_users:
        raise InvalidArgumentError("--user and --all cannot be combined")
    if user:
        run(ctx, "session.list", username=user)
    else:
        run(ctx, "session.list" if all_users else "self.session.list")


@session_app.command("show")
def session_show(ctx: typer.Context, session_id: str, admin: bool = typer.Option(False, "--admin")):
    """Inspect a session record."""
    run(ctx, "session.get" if admin else "self.session.get", session_id=session_id)


@session_app.command("revoke")
def session_revoke(ctx: typer.Context, session_id: str, admin: bool = typer.Option(False, "--admin")):
    """Revoke a session; revoking the current one disconnects the command."""
    confirm(ctx, f"Revoke session {session_id}?")
    run(ctx, "session.revoke" if admin else "self.session.revoke", session_id=session_id)


@session_app.command("revoke-all")
def session_revoke_all(ctx: typer.Context, user: Optional[str] = typer.Option(None, "--user")):
    """Revoke all personal sessions, or all sessions for a selected user."""
    if user:
        run(ctx, "session.revoke_all", username=user, confirmation="Revoke all selected sessions?")
    else:
        run(ctx, "self.session.revoke_all", confirmation="Revoke all selected sessions?")


@session_app.command("revoke-others")
def session_revoke_others(ctx: typer.Context):
    """Revoke all personal sessions except the current session."""
    confirm(ctx, "Revoke all other sessions?")
    run(ctx, "self.session.revoke_others")


@session_app.command("revoke-current")
def session_revoke_current(ctx: typer.Context):
    """Revoke this temporary CLI session; the connection closes."""
    confirm(ctx, "Revoke the current session?")
    run(ctx, "self.session.revoke", resolve_current_session=True)


@password_app.command("change")
def password_change(ctx: typer.Context, force: bool = typer.Option(False, "--force", help="Administrator policy override.")):
    """Change your password; all your interactive sessions are revoked."""
    confirm(ctx, "Change your password and revoke your sessions?")
    run(ctx, "self.password.change", force=force, prompt_current_password=True, prompt_new_password=True)


@password_app.command("reset")
def password_reset(ctx: typer.Context, username: str, force: bool = typer.Option(False, "--force", help="Override the password strength policy.")):
    """Reset a user's password as an administrator."""
    run(ctx, "password.reset", username=username, force=force, prompt_new_password=True, confirmation=f"Reset the password for {username}?")
