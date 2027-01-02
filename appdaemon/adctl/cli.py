import asyncio
import getpass
import math
import os
import re
import sqlite3
import sys
import warnings
from contextlib import contextmanager, closing
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Optional
from urllib.parse import urlparse

import aiohttp
import typer
from typer.core import TyperGroup
from rich.table import Table
from rich.text import Text
from pydantic import ValidationError

from appdaemon.stream_client import (
    AuthenticationError,
    ConnectionError,
    PermissionDeniedError,
    ProtocolError,
    RemoteOperationError,
    StreamClient,
    StreamClientError,
    TimeoutError as StreamTimeoutError,
    UnsupportedOperationError,
    validate_server_url,
)
from appdaemon.version import __version__
from appdaemon.auth import AuthConfigurationError, AuthManager, CredentialSafetyError, PasswordPolicyError
from appdaemon.http_auth import _TOKEN_PATTERN
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.models.config import MainConfig
from appdaemon.models.config.misc import StorageConfig
from appdaemon.storage import DatabaseOwnershipError, Storage, StorageError

from .exceptions import (
    InvalidArgumentError,
    OperationConflictError,
    ResourceNotFoundError,
)
from .presentation import console, print_json, safe_text, write_diagnostic
from .profiles import ProfileStore
from .auth_management import register as register_auth_management
from .config_management import register as register_config_management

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
    "--interactive",
    "--version",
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
    profile_add = any(normalized[index : index + 2] == ["profile", "add"] for index in range(len(normalized) - 1))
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
    pretty_exceptions_show_locals=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)
profile_app = typer.Typer(
    name="profile",
    help="Manage persistent connection profiles.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
profile_token_app = typer.Typer(
    name="token",
    help="Store or remove a local profile token; server tokens are not revoked.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
profile_app.add_typer(profile_token_app)
state_app = typer.Typer(
    name="state",
    help="Inspect AppDaemon state.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
auth_app = typer.Typer(
    name="auth",
    help="Inspect identity or provision managed authentication offline.",
    no_args_is_help=True,
)
app.add_typer(profile_app)
app.add_typer(state_app)
app.add_typer(auth_app)
register_auth_management(auth_app)
register_config_management(app)


def _show_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def global_options(
    ctx: typer.Context,
    profile: Optional[str] = typer.Option(None, "--profile", help="Connection profile name."),
    url: Optional[str] = typer.Option(None, "--url", help="AppDaemon server URL."),
    offline: bool = typer.Option(False, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory for offline operations."),
    client_config_dir: Optional[str] = typer.Option(None, "--client-config-dir", help="Override the local adctl profile configuration directory."),
    json_output: bool = typer.Option(False, "--json", help="Write machine-readable JSON results."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Write connection and operation diagnostics to stderr."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress nonessential success messages."),
    timeout: float = typer.Option(10.0, "--timeout", help="Connection and request timeout in seconds."),
    color: str = typer.Option("auto", "--color", help="Color mode: auto, always, or never."),
    no_color: bool = typer.Option(False, "--no-color", help="Disable ANSI color output."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm destructive operations."),
    interactive: bool = typer.Option(False, "--interactive", help="Use a temporary managed login instead of any token."),
    version: bool = typer.Option(False, "--version", callback=_show_version, is_eager=True, help="Show the local version and exit."),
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
        interactive=interactive,
    )


def diagnostic(options: dict, message: str) -> None:
    if options["verbose"]:
        write_diagnostic(f"adctl: {message}")


def secure_password_prompt(label: str, *, confirmation: bool = False) -> str:
    try:
        with warnings.catch_warnings():
            if sys.stdin.isatty():
                warnings.simplefilter("error", getpass.GetPassWarning)
            return typer.prompt(label, hide_input=True, confirmation_prompt=confirmation, err=True)
    except getpass.GetPassWarning as error:
        raise InvalidArgumentError("Unable to hide password input on this terminal") from error


def prompt_validated_password(label: str, manager: AuthManager, *, force: bool) -> str:
    while True:
        password = secure_password_prompt(label, confirmation=True)
        try:
            manager.validate_password(password, force=force, actor_can_override=True)
        except (CredentialSafetyError, PasswordPolicyError) as error:
            typer.echo(f"Error: {safe_text(error).plain}", err=True)
            continue
        return password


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
    token = None
    options["stored_token"] = False
    if not options["interactive"]:
        token = os.getenv("ADCTL_TOKEN")
        if token is None:
            token = store.token(selected_profile)
            options["stored_token"] = token is not None
    options["token"] = token
    password = store.password(selected_profile) if token is None and not options["interactive"] else None
    cookie = os.getenv("ADCTL_COOKIE") if token is None and not options["interactive"] else None
    return server_url, password, cookie, options


async def _missing_managed_login(base: str, timeout: float) -> RemoteOperationError:
    fallback = "Managed login is unavailable at this URL. The server may be older, use legacy authentication, or have an incorrect proxy path; check its version and configuration."
    try:
        async with StreamClient(base, timeout=timeout, client_name="adctl") as client:
            has_handshake_identity = client.auth_context is not None
            try:
                identity = await client.get_auth_context()
            except UnsupportedOperationError:
                return RemoteOperationError(
                    "unsupported_operation",
                    "Server does not support identity discovery and managed login is unavailable. Upgrade AppDaemon and configure managed authentication; also check the proxy path.",
                )
            method = identity.get("auth_method")
            if not has_handshake_identity and isinstance(method, str) and method.startswith("legacy"):
                return RemoteOperationError(
                    "unsupported_operation",
                    "Server is using legacy authentication mode. Configure managed authentication before using interactive management.",
                )
    except AuthenticationError:
        pass
    return RemoteOperationError("unavailable", fallback)


@asynccontextmanager
async def interactive_session(server_url: str, timeout: float):
    validate_server_url(server_url)
    parsed = urlparse(server_url)
    scheme = {"ws": "http", "wss": "https", "http": "http", "https": "https"}[parsed.scheme]
    origin = parsed._replace(scheme=scheme, path="", params="", query="", fragment="").geturl()
    prefix = parsed.path.rstrip("/")
    if prefix.endswith("/stream"):
        prefix = prefix[:-7]
    base = origin + prefix
    timeout_config = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True), timeout=timeout_config) as session:
        try:
            async with session.get(base + "/api/appdaemon/auth/csrf", allow_redirects=False) as response:
                if response.status == 404:
                    raise await _missing_managed_login(base, timeout)
                if response.status == 401:
                    raise AuthenticationError("Managed login initialization requires authentication")
                if response.status == 403:
                    raise PermissionDeniedError("Managed login initialization was forbidden")
                if response.status == 429:
                    raise RemoteOperationError("rate_limited", "Managed login is rate limited; try again later")
                if response.status != 200:
                    raise RemoteOperationError("unavailable", f"Managed login initialization failed (HTTP {response.status}); check server and proxy configuration.")
                try:
                    csrf_data = await response.json()
                except (ValueError, aiohttp.ContentTypeError) as error:
                    raise ProtocolError("Invalid managed login response") from error
                if not isinstance(csrf_data, dict) or not isinstance(csrf_data.get("csrf_token"), str):
                    raise ProtocolError("Invalid managed login response")
                csrf = csrf_data["csrf_token"]
            username = typer.prompt("Username", err=True)
            password = secure_password_prompt("Password")
            headers = {"Origin": origin, "X-CSRF-Token": csrf}
            async with session.post(base + "/api/appdaemon/auth/login", headers=headers, json={"username": username, "password": password}, allow_redirects=False) as response:
                if response.status != 200:
                    if response.status == 429:
                        raise RemoteOperationError("rate_limited", "Managed login is rate limited; try again later")
                    if response.status == 403:
                        raise PermissionDeniedError("Managed login was forbidden; check CSRF and proxy configuration")
                    if response.status == 400:
                        raise RemoteOperationError("invalid_argument", "Managed login request was rejected as invalid")
                    if response.status == 401:
                        raise AuthenticationError("Managed login failed: invalid credentials")
                    raise RemoteOperationError("unavailable", f"Managed login failed (HTTP {response.status}); check the server")
                cookie = response.cookies.get("ad_session")
                if cookie is None:
                    raise AuthenticationError("Managed login did not return a session")
                credential = cookie.value
            password = ""
            try:
                yield credential
            finally:
                try:
                    async with session.post(base + "/api/appdaemon/auth/logout", headers=headers, json={}, allow_redirects=False) as response:
                        if response.status != 200:
                            raise AuthenticationError(f"Managed logout failed (HTTP {response.status}); the temporary session may remain active.")
                except asyncio.TimeoutError as error:
                    raise StreamTimeoutError(
                        "Managed logout timed out; command outcome may be uncertain and the temporary session may remain active. Reauthenticate and verify; do not retry automatically."
                    ) from error
                except (aiohttp.ClientError, OSError) as error:
                    raise ConnectionError(
                        "Managed logout failed; command outcome may be uncertain and the temporary session may remain active. Reauthenticate and verify; do not retry automatically."
                    ) from error
        except asyncio.TimeoutError as error:
            raise StreamTimeoutError("Timed out during managed authentication") from error
        except (aiohttp.ClientError, OSError) as error:
            raise ConnectionError("Unable to connect for managed authentication") from error


def redact_stream_error(error: StreamClientError, *secrets: object) -> StreamClientError:
    message = str(error)
    for secret in secrets:
        if isinstance(secret, str) and secret:
            message = message.replace(secret, "[redacted]")
    if message == str(error):
        return error
    if isinstance(error, RemoteOperationError):
        return RemoteOperationError(error.code, message)
    return type(error)(message)


@asynccontextmanager
async def stream_connection(
    server_url: str,
    password: str | None,
    cookie: str | None,
    options: dict,
):
    if options.get("interactive"):
        async with interactive_session(server_url, options["timeout"]) as credential:
            client = StreamClient(server_url, session_cookie=credential, timeout=options["timeout"], client_name="adctl")
            try:
                await client.connect()
                yield client
            except StreamClientError as error:
                redacted = redact_stream_error(error, credential)
                if redacted is error:
                    raise
                raise redacted from None
            finally:
                await client.close()
        return
    client = StreamClient(
        server_url,
        password=password,
        cookie=cookie,
        token=options.get("token"),
        timeout=options["timeout"],
        client_name="adctl",
    )
    diagnostic(options, "Connecting to AppDaemon Stream API")
    try:
        try:
            await client.connect()
        except AuthenticationError:
            if options.get("stored_token"):
                raise AuthenticationError("Stored profile token was rejected; replace or remove it, or use --interactive") from None
            raise
        diagnostic(options, "Connected to AppDaemon Stream API")
        yield client
    except StreamClientError as error:
        redacted = redact_stream_error(error, password, cookie, options.get("token"))
        if redacted is error:
            raise
        raise redacted from None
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
    """Remove a profile and its local credentials, without revoking server tokens."""
    options = ctx.find_root().obj
    profile_store(options).remove(name)
    if options["json"]:
        print_json({"removed": name})
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Removed profile ", style="green") + safe_text(name, style="cyan"))


def selected_credential_profile(options: dict, store: ProfileStore) -> tuple[str, str]:
    data = store.load()
    name = options["profile"] or os.getenv("ADCTL_PROFILE") or data["default"]
    if name is None:
        raise InvalidArgumentError("No profile selected; create a profile or pass --profile")
    if name not in data["profiles"]:
        raise ResourceNotFoundError("Connection profile does not exist")
    return name, data["profiles"][name]["url"]


async def validate_profile_token(server_url: str, token: str, options: dict) -> dict:
    validation_options = {**options, "token": token, "interactive": False, "stored_token": False}
    try:
        async with stream_connection(server_url, None, None, validation_options) as client:
            identity = await client.get_auth_context()
    except AuthenticationError:
        raise AuthenticationError("Token authentication failed: the credential was rejected or expired") from None
    except StreamClientError as error:
        redacted = redact_stream_error(error, token)
        if redacted is error:
            raise
        raise redacted from None
    username = identity.get("username")
    method = identity.get("auth_method")
    capabilities = identity.get("capabilities")
    if (
        not isinstance(username, str)
        or not username
        or method != "access_token"
        or not isinstance(capabilities, list)
        or not all(isinstance(capability, str) for capability in capabilities)
        or any(token in value for value in [username, *capabilities])
    ):
        raise ProtocolError("Server returned invalid token identity information")
    return {"username": username, "auth_method": method, "capabilities": capabilities}


@profile_token_app.command("set")
def profile_token_set(
    ctx: typer.Context,
    storage: str = typer.Option("auto", "--storage", help="Storage backend: auto, keyring, or file."),
    from_env: bool = typer.Option(False, "--from-env", help="Read ADCTL_TOKEN instead of prompting (for scripts)."),
    no_validate: bool = typer.Option(False, "--no-validate", help="Skip server authentication; still check token format."),
) -> None:
    """Store or replace the selected profile's token; input is never echoed.

    With no --profile, uses ADCTL_PROFILE or the configured default profile.
    Auto prefers a supported OS keyring; otherwise it uses a private local file.
    Use --storage file if an installed keyring is unavailable or locked.
    By default, authenticate the new token at the profile URL and show its
    username, authentication method, and effective capabilities. URL and
    credential overrides do not affect this check. --no-validate stores an
    unverified token for offline provisioning, but still checks its format.
    A failed validation leaves any previous token unchanged.
    This command never creates or revokes a server token.
    """
    options = ctx.find_root().obj
    store = profile_store(options)
    name, server_url = selected_credential_profile(options, store)
    if storage not in {"auto", "file", "keyring"}:
        raise InvalidArgumentError("Token storage must be auto, file, or keyring")
    if options["offline"] and not no_validate:
        raise InvalidArgumentError("Token validation requires an online connection; use --no-validate to store it unverified")
    if from_env:
        token = os.getenv("ADCTL_TOKEN")
        if token is None:
            raise InvalidArgumentError("ADCTL_TOKEN must be set when using --from-env")
    else:
        if not sys.stdin.isatty():
            raise InvalidArgumentError("Token entry requires a terminal; use --from-env for non-interactive execution")
        token = secure_password_prompt("Token")
    if _TOKEN_PATTERN.fullmatch(token) is None:
        raise InvalidArgumentError("Invalid access token format")
    identity = None if no_validate else asyncio.run(validate_profile_token(server_url, token, options))
    backend = store.set_token(name, token, storage, expected_url=server_url)
    if backend == "file":
        typer.echo("Token stored in a private local file, not the OS keyring.", err=True)
    if no_validate:
        typer.echo("Warning: token was not verified against the server.", err=True)
    if options["json"]:
        result = {"profile": name, "storage": backend, "verified": identity is not None}
        if identity is not None:
            result["identity"] = identity
        print_json(result)
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Stored local token for ", style="green") + safe_text(name, style="cyan"))
        if identity is not None:
            _print_label_value(options, "Username: ", identity["username"])
            _print_label_value(options, "Authentication: ", identity["auth_method"])
            _print_label_value(options, "Capabilities: ", ", ".join(identity["capabilities"]))


@profile_token_app.command("remove")
def profile_token_remove(ctx: typer.Context) -> None:
    """Remove the selected profile's local token without revoking it on the server."""
    options = ctx.find_root().obj
    store = profile_store(options)
    name, _ = selected_credential_profile(options, store)
    removed = store.remove_token(name)
    if options["json"]:
        print_json({"profile": name, "removed": removed})
    elif not options["quiet"]:
        message = "Removed local token for " if removed else "No local token for "
        console(options["color"], options["no_color"]).print(Text(message, style="green") + safe_text(name, style="cyan"))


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


def _load_offline_config(config_dir: Path, *, require_file: bool = False) -> tuple[AuthConfig, StorageConfig | None]:
    from appdaemon.utils.file.discovery import MAIN_CONFIG_FILES

    for name in MAIN_CONFIG_FILES:
        path = config_dir / name
        if path.is_file():
            try:
                from appdaemon.utils import read_config_file

                raw = read_config_file(path)
            except Exception as error:
                raise InvalidArgumentError("Could not read the AppDaemon configuration") from error
            if not isinstance(raw, dict):
                raise InvalidArgumentError("Invalid AppDaemon configuration")
            auth = raw.get("auth")
            # Compatibility for configurations created during initial development.
            if auth is None or auth == {}:
                appdaemon = raw.get("appdaemon")
                if appdaemon is None:
                    appdaemon = {}
                if not isinstance(appdaemon, dict):
                    raise InvalidArgumentError("Invalid AppDaemon configuration")
                auth = appdaemon.get("auth", {})
            try:
                auth_config = AuthConfig.model_validate(auth)
                storage = raw.get("storage")
                storage_config = StorageConfig.model_validate(storage) if storage is not None else None
                return auth_config, storage_config
            except ValidationError as error:
                raise InvalidArgumentError("Invalid authentication or storage configuration") from error
    if require_file:
        raise InvalidArgumentError("Offline authentication changes require an appdaemon.toml or appdaemon.yaml configuration")
    return AuthConfig(), None


def _offline_storage(config_dir: Path, storage_config: StorageConfig | None) -> Storage:
    try:
        return Storage(config_dir, storage_config.url if storage_config else None)
    except StorageError as error:
        raise InvalidArgumentError(str(error)) from error


def _unresolved_config_reference(value: object) -> bool:
    if isinstance(value, dict):
        return any(_unresolved_config_reference(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_unresolved_config_reference(item) for item in value)
    return isinstance(value, str) and re.match(r"^!(secret|env)\s+\w+$", value) is not None


@auth_app.command("validate")
def auth_validate(
    ctx: typer.Context,
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Validate managed authentication prerequisites without activating it."""
    options = apply_auth_local_options(ctx, json_output=json_output, offline=offline, config_dir=config_dir)
    directory = _offline_config_dir(options)
    _load_offline_config(directory, require_file=True)
    from appdaemon.utils.file.discovery import MAIN_CONFIG_FILES

    config_file = next(directory / name for name in MAIN_CONFIG_FILES if (directory / name).is_file())
    from appdaemon.utils import read_config_file

    try:
        raw = read_config_file(config_file)
        if not isinstance(raw, dict) or not isinstance(raw.get("appdaemon"), dict):
            raise ValueError("Invalid AppDaemon configuration")
        if _unresolved_config_reference(raw):
            raise ValueError("Unresolved configuration reference")
        raw["appdaemon"]["config_file"] = config_file
        raw["appdaemon"]["config_dir"] = directory
        config = MainConfig.model_validate(raw)
    except (ValidationError, ValueError, TypeError, OSError) as error:
        raise InvalidArgumentError("Invalid AppDaemon, authentication, HTTP or trusted proxy configuration") from error
    auth_config, storage_config, http_config = config.auth, config.storage, config.http
    if http_config is not None and http_config.url is None:
        raise InvalidArgumentError("HTTP configuration requires a URL")
    if http_config is not None and http_config.transport != "ws":
        raise InvalidArgumentError("Managed authentication requires WebSocket transport")
    if auth_config.allow_legacy_password and (http_config is None or http_config.password is None or not http_config.password.get_secret_value()):
        raise InvalidArgumentError("Legacy password compatibility requires an HTTP password")
    manager = AuthManager(
        _offline_storage(directory, storage_config),
        config=auth_config.model_copy(update={"mode": "legacy"}),
        runtime_lifecycle=False,
    )

    async def validate() -> None:
        with _database_admin_lock(manager.storage), _offline_admin_lock(directory):
            try:
                await manager.storage.initialize()
                await manager.initialize()
                await manager.ensure_interactive_administrator()
            finally:
                try:
                    await manager.dispose()
                finally:
                    await manager.storage.dispose()

    try:
        asyncio.run(validate())
    except AuthConfigurationError as error:
        raise InvalidArgumentError(str(error)) from error
    data = {
        "config_file": str(config_file),
        "database": str(manager.storage.database_path),
        "validated": True,
        "managed_external_authentication_active": False,
        "activation": "select auth.mode: managed in the configuration; configuration was not changed",
    }
    if options["json"]:
        print_json(data)
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Managed authentication prerequisites validated.", style="green"))
        output.print(Text(data["activation"], style="yellow"))


@contextmanager
def _database_admin_lock(storage: Storage):
    ownership = storage.database_ownership()
    try:
        ownership.acquire()
    except DatabaseOwnershipError as error:
        raise OperationConflictError(str(error)) from error
    try:
        yield
    finally:
        ownership.release()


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


@auth_app.command("status")
def auth_status(
    ctx: typer.Context,
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Show offline authentication database status without migrating or creating a database."""
    options = apply_auth_local_options(ctx, json_output=json_output, offline=offline, config_dir=config_dir)
    server_config_dir = _offline_config_dir(options)
    _, storage_config = _load_offline_config(server_config_dir)
    storage = _offline_storage(server_config_dir, storage_config)
    database = storage.database_path
    provisioned = False
    user_count = 0
    revision = None
    if database is not None and database.is_file():
        try:
            connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        except sqlite3.Error as error:
            raise InvalidArgumentError("Authentication database cannot be read") from error
        with closing(connection):
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "auth_users" in tables:
                user_count = int(connection.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0])
                provisioned = user_count > 0
            if "alembic_version" in tables:
                row = connection.execute("SELECT version_num FROM alembic_version").fetchone()
                revision = row[0] if row else None
    data = {
        "mode": "offline",
        "database": str(database) if database is not None else None,
        "provisioned": provisioned,
        "user_count": user_count,
        "schema_revision": revision,
        "managed_external_authentication_active": None,
    }
    if options["json"]:
        print_json(data)
    else:
        output = console(options["color"], options["no_color"])
        output.print(Text("Offline authentication status", style="blue"))
        _print_label_value(options, "Database: ", str(database))
        _print_label_value(options, "Provisioned: ", "yes" if provisioned else "no")
        _print_label_value(options, "Users: ", user_count)
        _print_label_value(options, "Schema revision: ", revision or "not initialized")
        output.print(Text("Live authentication status is not checked by this offline command", style="yellow"))


@auth_app.command("whoami")
def auth_whoami(ctx: typer.Context) -> None:
    """Show the current online identity and advisory capabilities."""
    server_url, password, cookie, options = run_online(ctx)

    async def fetch() -> dict:
        async with stream_connection(server_url, password, cookie, options) as client:
            return await client.get_auth_context()

    data = asyncio.run(fetch())
    if options["json"]:
        print_json(data)
    else:
        _print_label_value(options, "Principal: ", data.get("principal") or "unknown")
        _print_label_value(options, "Username: ", data.get("username") or "unknown")
        _print_label_value(options, "Display name: ", data.get("display_name") or "unknown")
        _print_label_value(options, "Authentication: ", data.get("auth_method") or "unknown")
        administrator = data.get("is_administrator")
        _print_label_value(options, "Administrator: ", "unknown" if administrator is None else "yes" if administrator else "no")
        capabilities = data.get("capabilities")
        _print_label_value(options, "Capabilities: ", ", ".join(capabilities) if capabilities is not None else "unknown")


@auth_app.command("password-policy")
def auth_password_policy(
    ctx: typer.Context,
    json_output: Optional[bool] = typer.Option(None, "--json", help="Write machine-readable JSON results."),
    offline: Optional[bool] = typer.Option(None, "--offline", help="Select local/offline management mode."),
    config_dir: Optional[str] = typer.Option(None, "--config-dir", help="Local AppDaemon server configuration directory."),
) -> None:
    """Display the effective offline password policy."""
    options = apply_auth_local_options(ctx, json_output=json_output, offline=offline, config_dir=config_dir)
    server_config_dir = _offline_config_dir(options)
    auth_config, _ = _load_offline_config(server_config_dir)
    policy = AuthManager(
        Storage(server_config_dir),
        config=auth_config,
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
    options = apply_auth_local_options(ctx, json_output=json_output, offline=offline, config_dir=config_dir)
    server_config_dir = _offline_config_dir(options)
    auth_config, storage_config = _load_offline_config(server_config_dir, require_file=True)
    manager = AuthManager(
        _offline_storage(server_config_dir, storage_config),
        config=auth_config.model_copy(update={"mode": "legacy"}),
        runtime_lifecycle=False,
    )

    policy = manager.get_password_policy()
    if policy.enabled:
        console(options["color"], options["no_color"], stderr=True).print(
            Text(
                f"Password requirements: {policy.min_length}-{policy.max_length} characters" + ("; reject common passwords" if policy.reject_common_passwords else ""),
                style="yellow",
            )
        )
    else:
        console(options["color"], options["no_color"], stderr=True).print(Text("Password strength policy is disabled; passwords must be non-empty.", style="yellow"))

    username = typer.prompt("Administrator username", err=True)
    password = prompt_validated_password("Password", manager, force=force)

    async def provision() -> dict:
        with _database_admin_lock(manager.storage), _offline_admin_lock(server_config_dir):
            try:
                await manager.storage.initialize()
                await manager.initialize()
                user = await manager.bootstrap_administrator(username, password, force=force)
                return {"username": user.username, "managed_external_authentication_active": False}
            finally:
                try:
                    await manager.dispose()
                finally:
                    await manager.storage.dispose()

    data = asyncio.run(provision())
    if options["json"]:
        print_json(data)
    elif not options["quiet"]:
        output = console(options["color"], options["no_color"])
        output.print(Text("Administrator provisioned: ", style="green") + safe_text(data["username"], style="cyan"))
        output.print(Text("Run auth validate, then explicitly select managed mode in the configuration", style="yellow"))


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
    options = apply_auth_local_options(ctx, json_output=json_output, offline=offline, config_dir=config_dir)
    server_config_dir = _offline_config_dir(options)
    auth_config, storage_config = _load_offline_config(server_config_dir, require_file=True)
    manager = AuthManager(
        _offline_storage(server_config_dir, storage_config),
        config=auth_config.model_copy(update={"mode": "legacy"}),
        runtime_lifecycle=False,
    )

    policy = manager.get_password_policy()
    if policy.enabled:
        console(options["color"], options["no_color"], stderr=True).print(
            Text(
                f"Password requirements: {policy.min_length}-{policy.max_length} characters",
                style="yellow",
            )
        )
    else:
        console(options["color"], options["no_color"], stderr=True).print(Text("Password strength policy is disabled; passwords must be non-empty.", style="yellow"))

    async def recover() -> dict:
        with _database_admin_lock(manager.storage), _offline_admin_lock(server_config_dir):
            try:
                await manager.storage.initialize()
                await manager.initialize()
                target = await manager.get_user(username)
                password = prompt_validated_password("New password", manager, force=force)
                user = await manager.set_password(
                    target["id"],
                    password,
                    force=force,
                    actor_can_override=True,
                    recovery=True,
                )
                return {"username": user.username}
            finally:
                try:
                    await manager.dispose()
                finally:
                    await manager.storage.dispose()

    data = asyncio.run(recover())
    if options["json"]:
        print_json(data)
    elif not options["quiet"]:
        console(options["color"], options["no_color"]).print(Text("Password reset and interactive sessions revoked: ", style="green") + safe_text(data["username"], style="cyan"))
