import sys

import typer

from appdaemon.stream_client import (
    AuthenticationError,
    ConnectionError,
    InvalidArgumentError,
    PermissionDeniedError,
    RemoteOperationError,
    StreamClientError,
    TimeoutError,
)

from .cli import app
from .exceptions import ADCTLError
from .presentation import safe_text


def normalize_trailing_help(args: list[str]) -> list[str]:
    """Treat a final ``help`` token as the standard help option."""
    normalized = args.copy()
    if normalized and normalized[-1] == "help":
        normalized[-1] = "--help"
    return normalized


def main(args: list[str] | None = None) -> int:
    try:
        app(args=normalize_trailing_help(sys.argv[1:] if args is None else args))
        return 0
    except ADCTLError as error:
        typer.echo(f"Error: {safe_text(error).plain}", err=True)
        return getattr(error, "exit_code", 1)
    except StreamClientError as error:
        typer.echo(f"Error: {safe_text(error).plain}", err=True)
        if isinstance(error, RemoteOperationError):
            return {"invalid_argument": 2, "not_found": 6, "conflict": 7, "protected_resource": 7, "rate_limited": 8}.get(error.code, 1)
        codes = {InvalidArgumentError: 2, ConnectionError: 3, AuthenticationError: 4, PermissionDeniedError: 5, TimeoutError: 8}
        return next((code for error_type, code in codes.items() if isinstance(error, error_type)), 1)
    except KeyboardInterrupt:
        typer.echo("Error: Operation interrupted", err=True)
        return 130
    except typer.Exit as exit:
        return exit.exit_code


if __name__ == "__main__":
    sys.exit(main())
