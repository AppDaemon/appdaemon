import sys
import re
import sqlite3
import traceback

import typer
from sqlalchemy.exc import SQLAlchemyError

from appdaemon.auth import (
    AuthConfigurationError,
    AuthError,
    AuthenticationError as OfflineAuthenticationError,
    AuthorizationError,
    CredentialSafetyError,
    PasswordPolicyError,
    ProtectedAdministratorError,
)
from appdaemon.storage import StorageError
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
    except AuthError as error:
        message = str(error)
        safe_messages = {
            "Password must be a non-empty string",
            "Password exceeds the technical 4096-byte limit",
            "Password is too common",
            "Password policy override requires administrator authorization",
            "Username must be a non-empty string without surrounding whitespace",
            "Authentication has already been provisioned",
            "User does not exist",
            "Managed authentication requires a usable interactive administrator",
        }
        if message not in safe_messages and not re.fullmatch(r"Password must contain at (?:least|most) [0-9]+ characters", message):
            message = "Authentication operation failed; check the account and configuration"
        typer.echo(f"Error: {message}", err=True)
        if isinstance(error, (CredentialSafetyError, PasswordPolicyError, AuthConfigurationError)):
            return 2
        if isinstance(error, AuthorizationError):
            return 5
        if isinstance(error, OfflineAuthenticationError):
            return 6
        if isinstance(error, ProtectedAdministratorError):
            return 7
        return 7
    except (StorageError, SQLAlchemyError, sqlite3.Error):
        typer.echo("Error: Local storage or configuration failed; check the database path, permissions and migration logs", err=True)
        return 1
    except OSError:
        typer.echo("Error: Unable to access a required file or connection; check permissions and availability", err=True)
        return 1
    except KeyboardInterrupt:
        typer.echo("Error: Operation interrupted", err=True)
        return 130
    except typer.Exit as exit:
        return exit.exit_code
    except Exception as error:
        typer.echo("Unexpected error (details and local values withheld):", err=True)
        traceback.print_tb(error.__traceback__, file=sys.stderr)
        typer.echo(type(error).__name__, err=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
