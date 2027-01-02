"""Online configuration management commands."""

import asyncio
import json
import sys
from pathlib import Path
from typing import Optional

import typer

from appdaemon.stream_client import StreamClientError

from .exceptions import InvalidArgumentError
from .presentation import print_json

config_app = typer.Typer(help="Inspect and manage saved configuration online.", no_args_is_help=True)


def register(app: typer.Typer) -> None:
    app.add_typer(config_app, name="config")


def _reject_nonfinite(_value: str):
    raise ValueError("Non-finite JSON number")


def _read_edits(source: str) -> list:
    try:
        contents = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        document = json.loads(contents, parse_constant=_reject_nonfinite)
    except (OSError, UnicodeError, ValueError):
        raise InvalidArgumentError("Unable to read a valid JSON edits request") from None
    if isinstance(document, dict) and set(document) == {"edits"}:
        document = document["edits"]
    if not isinstance(document, list) or not all(isinstance(edit, dict) for edit in document):
        raise InvalidArgumentError("Edits request must be a JSON array or an object containing only an edits array")
    return document


def _strings(value):
    if isinstance(value, str) and value:
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _redact_field_errors(result, edits):
    if not isinstance(result, dict) or not isinstance(result.get("errors"), list):
        return result
    secrets = sorted({s for edit in edits for s in _strings(edit.get("value"))}, key=len, reverse=True)
    result = dict(result)
    result["errors"] = [
        {key: _redact_text(value, secrets) if isinstance(value, str) else value for key, value in error.items()}
        if isinstance(error, dict) else error
        for error in result["errors"]
    ]
    return result


def _redact_text(value, secrets):
    for secret in secrets:
        value = value.replace(secret, "[redacted]")
    return value


def _run(ctx: typer.Context, action: str, *, revision: Optional[str] = None, source: Optional[str] = None, active: bool = False):
    from .cli import redact_stream_error, run_online, stream_connection

    url, password, cookie, options = run_online(ctx)
    if revision is not None and not revision.strip():
        raise InvalidArgumentError("Revision must be non-empty")
    edits = _read_edits(source) if source is not None else None

    async def perform():
        async with stream_connection(url, password, cookie, options) as client:
            try:
                return await client.config_manage(action, expected_revision=revision, edits=edits)
            except StreamClientError as error:
                secrets = [s for edit in edits or [] for s in _strings(edit.get("value"))]
                redacted = redact_stream_error(error, *secrets)
                if redacted is error:
                    raise
                raise redacted from None

    result = asyncio.run(perform())
    if edits is not None:
        result = _redact_field_errors(result, edits)
    if active and isinstance(result, dict):
        result = {**result, "values": result.get("active_values")}
    if options["json"]:
        print_json(result)
    elif not options["quiet"]:
        typer.echo(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=True))
    if action == "validate" and isinstance(result, dict) and result.get("valid") is False:
        raise typer.Exit(2)


@config_app.command("metadata")
def metadata(ctx: typer.Context):
    """Show server-provided configuration field metadata."""
    _run(ctx, "metadata")


@config_app.command("show")
def show(ctx: typer.Context, active: bool = typer.Option(False, "--active", help="Show active rather than saved values.")):
    """Show the saved configuration and revision, or the active values."""
    _run(ctx, "inspect", active=active)


@config_app.command("validate")
def validate(ctx: typer.Context, edits: str = typer.Argument(..., help="JSON edits file, or - for stdin."), revision: str = typer.Option(..., "--revision", help="Expected saved revision.")):
    """Validate JSON edits against an explicit saved revision."""
    _run(ctx, "validate", revision=revision, source=edits)


@config_app.command("save")
def save(ctx: typer.Context, edits: str = typer.Argument(..., help="JSON edits file, or - for stdin."), revision: str = typer.Option(..., "--revision", help="Expected saved revision.")):
    """Save JSON edits without applying or restarting AppDaemon."""
    _run(ctx, "save", revision=revision, source=edits)


@config_app.command("convert")
def convert(ctx: typer.Context, revision: str = typer.Option(..., "--revision", help="Expected saved revision.")):
    """Convert the saved configuration without applying it."""
    _run(ctx, "convert", revision=revision)
