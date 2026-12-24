import asyncio
import math
import os
from contextlib import asynccontextmanager
from typing import Optional

import typer
from rich.table import Table
from rich.text import Text

from appdaemon.stream_client import ProtocolError, StreamClient
from appdaemon.version import __version__

from .exceptions import (
    InvalidArgumentError,
    ResourceNotFoundError,
)
from .presentation import console, print_json, safe_text, write_diagnostic
from .profiles import ProfileStore

app = typer.Typer(
    name="adctl",
    help="Manage AppDaemon through the Stream API.",
    no_args_is_help=True,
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
app.add_typer(profile_app)
app.add_typer(state_app)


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
