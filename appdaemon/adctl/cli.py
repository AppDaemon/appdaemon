import asyncio
import math
import os
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Optional

import typer
from typer.core import TyperGroup
from rich.table import Table
from rich.text import Text

from appdaemon.stream_client import ProtocolError, StreamClient
from appdaemon.version import __version__
from appdaemon.auth import AuthManager
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.storage import Storage

from .exceptions import (
    InvalidArgumentError,
    OperationConflictError,
    ResourceNotFoundError,
)
from .presentation import console, print_json, safe_text, write_diagnostic
from .profiles import ProfileStore

GLOBAL_VALUE_OPTIONS = {
    "--profile",
    "--url",
    "--offline",
    "--config-dir",
    "--client-config-dir",
    "--json",
    "--verbose",
    "--quiet",
    "--timeout",
    "--color",
    "--no-color",
    "--yes",
    "-v",
    "-q",
    "-y",
}

GLOBAL_OPTIONS_WITH_VALUES = {
    "--profile",
    "--url",
    "--config-dir",
    "--client-config-dir",
    "--timeout",
    "--color",
}


def normalize_global_options(args: list[str]) -> list[str]:
    """Allow global adctl options before or after any subcommand."""
    normalized = list(args)
    profile_add = any(
        normalized[index:index + 2] == ["profile", "add"]
        for index in range(len(normalized) - 1)
    )
    globals_: list[str] = []
    remaining: list[str] = []
    index = 0
    while index < len(normalized):
        argument = normalized[index]
        option = argument.split("=", 1)[0]
        if profile_add and option == "--url":
            remaining.append(argument)
            if "=" not in argument:
                if index + 1 < len(normalized):
                    index += 1
                    remaining.append(normalized[index])
            index += 1
            continue
        if option in GLOBAL_OPTIONS_WITH_VALUES:
            globals_.append(argument)
            if "=" not in argument:
                if index + 1 >= len(normalized):
                    remaining.append(argument)
                    index += 1
                    continue
                index += 1
                globals_.append(normalized[index])
        elif option in GLOBAL_VALUE_OPTIONS:
            globals_.append(argument)
        else:
            remaining.append(argument)
        index += 1
    return globals_ + remaining


class FlexibleTyper(typer.Typer):
    def __call__(self, *args, **kwargs):
        if "args" in kwargs and kwargs["args"] is not None:
            kwargs["args"] = normalize_global_options(list(kwargs["args"]))
        elif args and isinstance(args[0], (list, tuple)):
            args = (normalize_global_options(list(args[0])), *args[1:])
        return super().__call__(*args, **kwargs)


class FlexibleTyperGroup(TyperGroup):
    def parse_args(self, ctx, args):
        return super().parse_args(ctx, normalize_global_options(args))


app = FlexibleTyper(
    name="adctl",
    help="Manage AppDaemon through the Stream API.",
    no_args_is_help=True,
    cls=FlexibleTyperGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
)
profile_app = typer.Typer(
    name="profile",
    help="Manage persistent connection profiles.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
state_app = typer.Typer(
    name="state",
    help="Inspect AppDaemon state.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
auth_app = typer.Typer(
    name="auth",
    help="Inspect and provision managed authentication in offline mode.",
    no_args_is_help=True,
)
app.add_typer(profile_app)
app.add_typer(state_app)
app.add_typer(auth_app)


@app.callback()
def global_options(
    ctx: typer.Context,
    profile: Optional[str] = typer.Option(None, "--profile", help="Connection profile name."),
    url: Optional[str] = typer.Option(None, "--url", help="AppDaemon server URL."),
    offline: bool = typer.Option(False, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(
        None, "--config-dir", help="Local AppDaemon server configuration directory for offline operations."
    ),
    client_config_dir: Optional[str] = typer.Option(
        None, "--client-config-dir", help="Override the local adctl profile configuration directory."
    ),
    json_output: bool = typer.Option(False, "--json", help="Write machine-readable JSON results."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Write connection and operation diagnostics to stderr."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress nonessential success messages."),
    timeout: float = typer.Option(10.0, "--timeout", help="Connection and request timeout in seconds."),
    color: str = typer.Option("auto", "--color", help="Color mode: auto, always, or never."),
    no_color: bool = typer.Option(False, "--no-color", help="Disable ANSI color output."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm destructive operations."),
) -> None:
    if color not in {"auto", "always", "never"}:
        raise InvalidArgumentError("--color must be one of: auto, always, never")
    if not math.isfinite(timeout) or timeout <= 0:
        raise InvalidArgumentError("--timeout must be a finite number greater than zero")
    if verbose and quiet:
        raise InvalidArgumentError("--verbose and --quiet cannot be used together")
    if offline and (url or profile):
        raise InvalidArgumentError("--offline cannot be combined with --url or --profile")
    ctx.ensure_object(dict)
    ctx.obj.update(
        profile=profile,
        url=url,
        offline=offline,
        config_dir=config_dir,
        client_config_dir=client_config_dir,
        json=json_output,
        verbose=verbose,
        quiet=quiet,
        timeout=timeout,
        color=color,
        no_color=no_color,
        yes=yes,
    )


def diagnostic(options: dict, message: str) -> None:
    if options["verbose"]:
        write_diagnostic(f"adctl: {message}")


def apply_auth_local_options(
    ctx: typer.Context,
    *,
    json_output: Optional[bool],
    offline: Optional[bool],
    config_dir: Optional[str],
) -> dict:
    options = ctx.find_root().obj
    if json_output is not None:
        options["json"] = json_output
    if offline is not None:
        if offline:
            options["offline"] = True
        elif options["offline"] is not True:
            options["offline"] = False
    if config_dir is not None:
        options["config_dir"] = config_dir
    return options


def profile_store(options: dict) -> ProfileStore:
    return ProfileStore(options["client_config_dir"])


def run_online(ctx: typer.Context) -> tuple[str, str | None, str | None, dict]:
    options = ctx.find_root().obj
    if options["offline"]:
        raise InvalidArgumentError("This operation is not supported in offline mode")
    store = profile_store(options)
    diagnostic(options, "Resolving online connection settings")
    server_url, selected_profile = store.resolve(url=options["url"], profile=options["profile"])
    password = store.password(selected_profile)
    cookie = os.getenv("ADCTL_COOKIE")
    return server_url, password, cookie, options


@asynccontextmanager
async def stream_connection(
    server_url: str,
    password: str | None,
    cookie: str | None,
    options: dict,
):
    client = StreamClient(
        server_url,
        password=password,
        cookie=cookie,
        timeout=options["timeout"],
        client_name="adctl",
    )
    diagnostic(options, "Connecting to AppDaemon Stream API")
    try:
        await client.connect()
        diagnostic(
            options,
            f"Connected to server {client.server_version} using Stream protocol {client.stream_version}",
        )
        yield client
    finally:
        await client.close()


def _print_label_value(
    options: dict,
    label: str,
    value,
    style: str = "cyan",
) -> None:
    line = Text(label, style="blue")
    line.append(safe_text(value, style=style))
    console(options["color"], options["no_color"]).print(line)


@app.command("version")
def version_command(ctx: typer.Context) -> None:
    """Show the local client version and, in online mode, the server version."""
    options = ctx.find_root().obj
    if options["offline"]:
        data = {"client_version": __version__, "mode": "offline"}
        diagnostic(options, "Showing local client version")
    else:
        server_url, password, cookie, options = run_online(ctx)

        async def fetch() -> dict:
            async with stream_connection(server_url, password, cookie, options) as client:
                return {
                    "client_version": __version__,
                    "server_version": client.server_version,
                    "stream_protocol_version": client.stream_version,
                    "mode": "online",
                }

        data = asyncio.run(fetch())
    if options["json"]:
        print_json(data)
    else:
        line = Text("adctl ", style="blue")
        line.append(safe_text(data["client_version"]))
        console(options["color"], options["no_color"]).print(line)
        if data["mode"] == "online":
            _print_label_value(options, "Server: ", data["server_version"])
            _print_label_value(options, "Stream protocol: ", data["stream_protocol_version"])


@app.command("status")
def status_command(ctx: typer.Context) -> None:
    """Show Stream API connection status and server versions."""
    server_url, password, cookie, options = run_online(ctx)

    async def fetch() -> dict:
        async with stream_connection(server_url, password, cookie, options) as client:
            return {
                "status": "connected",
                "server_version": client.server_version,
                "stream_protocol_version": client.stream_version,
            }

    data = asyncio.run(fetch())
    if options["json"]:
        print_json(data)
    else:
        output = console(options["color"], options["no_color"])
        output.print(Text("Connected", style="green"))
        _print_label_value(options, "Server: ", data["server_version"])
        _print_label_value(options, "Stream protocol: ", data["stream_protocol_version"])


@profile_app.command("add")
def profile_add(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Name of the profile."),
    url: str = typer.Option("http://localhost:5050", "--url", help="AppDaemon server URL."),
) -> None:
    """Create or replace a local connection profile."""
    options = ctx.find_root().obj
    profile_store(options).add(name, url)
    if options["json"]:
        print_json({"profile": name, "url": url})
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Added profile ", style="green") + safe_text(name, style="cyan"))


@profile_app.command("list")
def profile_list(ctx: typer.Context) -> None:
    """List local connection profiles."""
    options = ctx.find_root().obj
    data = profile_store(options).load()
    if options["json"]:
        print_json({"default": data["default"], "profiles": data["profiles"]})
        return
    table = Table("Name", "URL", "Default")
    for name, values in sorted(data["profiles"].items()):
        table.add_row(
            safe_text(name, style="cyan"),
            safe_text(values["url"]),
            "yes" if name == data["default"] else "",
        )
    console(options["color"], options["no_color"]).print(table)


@profile_app.command("show")
def profile_show(ctx: typer.Context, name: str) -> None:
    """Show one local connection profile."""
    options = ctx.find_root().obj
    data = profile_store(options).load()
    if name not in data["profiles"]:
        raise ResourceNotFoundError("Connection profile does not exist")
    result = {"name": name, "default": data["default"] == name, **data["profiles"][name]}
    if options["json"]:
        print_json(result)
    else:
        output = console(options["color"], options["no_color"])
        output.print(safe_text(name, style="cyan"))
        _print_label_value(options, "URL: ", result["url"])
        output.print(Text("Default: yes" if result["default"] else "Default: no"))


@profile_app.command("use")
def profile_use(ctx: typer.Context, name: str) -> None:
    """Set the default local connection profile."""
    options = ctx.find_root().obj
    profile_store(options).use(name)
    if options["json"]:
        print_json({"default": name})
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Default profile: ", style="green") + safe_text(name, style="cyan"))


@profile_app.command("remove")
def profile_remove(ctx: typer.Context, name: str) -> None:
    """Remove a local connection profile."""
    options = ctx.find_root().obj
    profile_store(options).remove(name)
    if options["json"]:
        print_json({"removed": name})
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Removed profile ", style="green") + safe_text(name, style="cyan"))


@state_app.command("list")
def state_list(
    ctx: typer.Context,
    namespace: Optional[str] = typer.Option(None, "--namespace", "-n", help="Limit results to a namespace."),
) -> None:
    """List state entities in the selected namespace (default: default)."""
    namespace = "default" if namespace is None else namespace
    if not namespace.strip():
        raise InvalidArgumentError("Namespace cannot be empty")
    server_url, password, cookie, options = run_online(ctx)

    async def fetch():
        async with stream_connection(server_url, password, cookie, options) as client:
            diagnostic(options, "Requesting state entities")
            return await client.request("get_state", {"namespace": namespace})

    data = asyncio.run(fetch())
    if options["json"]:
        print_json(data)
        return
    if data is not None and not isinstance(data, dict):
        raise InvalidArgumentError("AppDaemon returned an invalid state collection")
    table = Table("Namespace", "Entity", "State")
    for entity_id, state in sorted((data or {}).items()):
        state_value = state.get("state", "") if isinstance(state, dict) else state
        table.add_row(safe_text(namespace), safe_text(entity_id), safe_text(state_value))
    console(options["color"], options["no_color"]).print(table)


@state_app.command("get")
def state_get(
    ctx: typer.Context,
    entity: str = typer.Argument(..., help="Entity ID or namespace/entity ID."),
    namespace: Optional[str] = typer.Option(None, "--namespace", "-n", help="Namespace for the entity."),
) -> None:
    """Get one AppDaemon state entity from the selected namespace."""
    if not entity:
        raise InvalidArgumentError("Entity ID cannot be empty")
    if "/" in entity:
        if namespace is not None:
            raise InvalidArgumentError("Use either namespace/entity or --namespace, not both")
        parts = entity.split("/", 1)
        if not all(parts):
            raise InvalidArgumentError("Namespace/entity must include both values")
        namespace, entity = parts
    namespace = "default" if namespace is None else namespace
    if not namespace.strip():
        raise InvalidArgumentError("Namespace cannot be empty")
    server_url, password, cookie, options = run_online(ctx)

    async def fetch():
        async with stream_connection(server_url, password, cookie, options) as client:
            diagnostic(options, "Requesting one state entity")
            data = await client.request(
                "get_state",
                {"namespace": namespace, "entity_id": entity},
            )
            if data is None or data == {}:
                namespace_data = await client.request("get_state", {"namespace": namespace})
                if not isinstance(namespace_data, dict):
                    raise ProtocolError("AppDaemon returned an invalid state namespace")
                if entity not in namespace_data:
                    raise ResourceNotFoundError("State entity does not exist")
                data = namespace_data[entity]
            return data

    data = asyncio.run(fetch())
    if options["json"]:
        print_json(data)
    else:
        console(options["color"], options["no_color"]).print(safe_text(data))


def _offline_config_dir(options: dict) -> Path:
    if not options["offline"]:
        raise InvalidArgumentError("Authentication management commands require --offline")
    config_dir = Path(options["config_dir"]).expanduser().resolve() if options["config_dir"] else Path.cwd()
    if not config_dir.is_dir():
        raise InvalidArgumentError("The selected offline configuration directory does not exist")
    return config_dir


def _load_auth_config(config_dir: Path) -> AuthConfig:
    for name in ("appdaemon.yaml", "appdaemon.toml"):
        path = config_dir / name
        if path.is_file():
            try:
                from appdaemon.utils import read_config_file

                raw = read_config_file(path)
            except Exception as error:
                raise InvalidArgumentError("Could not read the AppDaemon configuration") from error
            auth = raw.get("auth", {}) if isinstance(raw, dict) else {}
            # Compatibility for configurations created during initial development.
            if not auth:
                appdaemon = raw.get("appdaemon", {}) if isinstance(raw, dict) else {}
                auth = appdaemon.get("auth", {}) if isinstance(appdaemon, dict) else {}
            try:
                return AuthConfig.model_validate(auth)
            except Exception as error:
                raise InvalidArgumentError("Invalid authentication configuration") from error
    return AuthConfig()


@contextmanager
def _offline_admin_lock(config_dir: Path):
    storage_dir = config_dir / ".storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    lock_path = storage_dir / ".auth-admin.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError) as error:
        os.close(descriptor)
        raise OperationConflictError("Another authentication administration operation is in progress") from error
    try:
        yield
    finally:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _ensure_instance_stopped(config_dir: Path) -> None:
    for pid_path in config_dir.glob("*.pid"):
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
        except (ValueError, ProcessLookupError):
            continue
        except PermissionError as error:
            raise OperationConflictError(
                "The AppDaemon instance appears to be running; stop it before offline authentication modification"
            ) from error
        raise OperationConflictError(
            "The AppDaemon instance appears to be running; stop it before offline authentication modification"
        )


@auth_app.command("status")
def auth_status(
    ctx: typer.Context,
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Show offline authentication database status without migrating or creating a database."""
    options = apply_auth_local_options(
        ctx, json_output=json_output, offline=offline, config_dir=config_dir
    )
    config_dir = _offline_config_dir(options)
    storage = Storage(config_dir)
    database = storage.database_path
    provisioned = False
    user_count = 0
    revision = None
    if database is not None and database.is_file():
        try:
            connection = sqlite3.connect(database)
        except sqlite3.Error as error:
            raise InvalidArgumentError("Authentication database cannot be read") from error
        with closing(connection):
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "auth_users" in tables:
                user_count = int(connection.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0])
                provisioned = user_count > 0
            if "alembic_version" in tables:
                row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
                revision = row[0] if row else None
    data = {
        "mode": "offline",
        "provisioned": provisioned,
        "user_count": user_count,
        "schema_revision": revision,
        "managed_external_authentication_active": False,
    }
    if options["json"]:
        print_json(data)
    else:
        output = console(options["color"], options["no_color"])
        output.print(Text("Offline authentication status", style="blue"))
        _print_label_value(options, "Provisioned: ", "yes" if provisioned else "no")
        _print_label_value(options, "Users: ", user_count)
        _print_label_value(options, "Schema revision: ", revision or "not initialized")
        output.print(Text("Managed external authentication is not active in Phase 1", style="yellow"))


@auth_app.command("password-policy")
def auth_password_policy(
    ctx: typer.Context,
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Display the effective offline password policy."""
    options = apply_auth_local_options(
        ctx, json_output=json_output, offline=offline, config_dir=config_dir
    )
    config_dir = _offline_config_dir(options)
    policy = AuthManager(
        Storage(config_dir),
        config=_load_auth_config(config_dir),
        runtime_lifecycle=False,
    ).get_password_policy()
    data = policy.as_dict()
    if options["json"]:
        print_json(data)
    else:
        output = console(options["color"], options["no_color"])
        output.print(Text("Password policy", style="blue"))
        for label, key in (
            ("Enabled", "enabled"),
            ("Minimum length", "min_length"),
            ("Maximum length", "max_length"),
            ("Reject common passwords", "reject_common_passwords"),
        ):
            _print_label_value(options, f"{label}: ", data[key])


@auth_app.command("bootstrap")
def auth_bootstrap(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Override configured password strength requirements."),
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Create the initial administrator account offline."""
    options = apply_auth_local_options(
        ctx, json_output=json_output, offline=offline, config_dir=config_dir
    )
    config_dir = _offline_config_dir(options)
    auth_config = _load_auth_config(config_dir)
    manager = AuthManager(Storage(config_dir), config=auth_config, runtime_lifecycle=False)

    policy = manager.get_password_policy()
    if policy.enabled:
        console(options["color"], options["no_color"]).print(
            Text(
                f"Password requirements: {policy.min_length}-{policy.max_length} characters"
                + ("; reject common passwords" if policy.reject_common_passwords else ""),
                style="yellow",
            )
        )
    else:
        console(options["color"], options["no_color"]).print(
            Text("Password strength policy is disabled; passwords must be non-empty.", style="yellow")
        )

    username = typer.prompt("Administrator username")
    password = typer.prompt("Password", hide_input=True)
    confirmation = typer.prompt("Confirm password", hide_input=True)
    if password != confirmation:
        raise InvalidArgumentError("Passwords do not match")

    async def provision() -> dict:
        _ensure_instance_stopped(config_dir)
        with _offline_admin_lock(config_dir):
            await manager.storage.initialize()
            await manager.initialize()
            user = await manager.bootstrap_administrator(username, password, force=force)
            return {"username": user.username, "managed_external_authentication_active": False}

    data = asyncio.run(provision())
    if options["json"]:
        print_json(data)
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Administrator provisioned: ", style="green") + safe_text(data["username"], style="cyan"))
        output.print(Text("Managed external authentication is not active in Phase 1", style="yellow"))


@auth_app.command("reset-password")
def auth_reset_password(
    ctx: typer.Context,
    username: str = typer.Argument(..., help="Username to recover."),
    force: bool = typer.Option(False, "--force", help="Override configured password strength requirements."),
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Reset an administrator password offline and revoke interactive sessions."""
    options = apply_auth_local_options(
        ctx, json_output=json_output, offline=offline, config_dir=config_dir
    )
    config_dir = _offline_config_dir(options)
    auth_config = _load_auth_config(config_dir)
    manager = AuthManager(Storage(config_dir), config=auth_config, runtime_lifecycle=False)

    policy = manager.get_password_policy()
    if policy.enabled:
        console(options["color"], options["no_color"]).print(
            Text(
                f"Password requirements: {policy.min_length}-{policy.max_length} characters",
                style="yellow",
            )
        )
    else:
        console(options["color"], options["no_color"]).print(
            Text("Password strength policy is disabled; passwords must be non-empty.", style="yellow")
        )

    password = typer.prompt("New password", hide_input=True)
    confirmation = typer.prompt("Confirm password", hide_input=True)
    if password != confirmation:
        raise InvalidArgumentError("Passwords do not match")

    async def recover() -> dict:
        _ensure_instance_stopped(config_dir)
        with _offline_admin_lock(config_dir):
            await manager.storage.initialize()
            await manager.initialize()
            user = await manager.set_password(
                username,
                password,
                force=force,
                actor_can_override=True,
                recovery=True,
            )
            return {"username": user.username}

    data = asyncio.run(recover())
    if options["json"]:
        print_json(data)
    elif not options["quiet"]:
        console(options["color"], options["no_color"]).print(
            Text("Password reset and interactive sessions revoked: ", style="green")
            + safe_text(data["username"], style="cyan")
        )
