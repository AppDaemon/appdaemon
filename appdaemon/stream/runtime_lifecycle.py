"""Negotiated managed-administrator transport for the existing process supervisor."""

import re
import sqlite3
from typing import Any

from appdaemon.authorization import ADMINISTRATOR, AuthenticationRequired, authorize
from appdaemon.runtime import RuntimeShutdownError
from appdaemon.supervisor import RuntimeReloadRejected
from appdaemon.stream.adstream import MutationError

_IDENTIFIER = re.compile(r"^[0-9a-f]{32}$")


def _supervisor(handler):
    supervisor = handler.AD.runtime_supervisor
    if not getattr(handler, "_runtime_reload_negotiated", False) or supervisor is None or handler.AD is not supervisor.active or supervisor.journal is None:
        raise MutationError("unsupported", "Negotiated runtime reload is unavailable.")
    return supervisor


def _owner(handler) -> str:
    context = handler.auth_context
    if context is None or context.user_id is None or context.method.startswith("legacy."):
        raise AuthenticationRequired
    return context.user_id


async def submit(handler, data: object) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"operation_id", "generation", "process_id"} or any(not isinstance(value, str) or not _IDENTIFIER.fullmatch(value) for value in data.values()):
        raise MutationError("invalid_argument", "A valid runtime reload identity is required.")
    supervisor = _supervisor(handler)
    try:
        operation = supervisor.reserve_reload(data["operation_id"], data["generation"], data["process_id"], _owner(handler))
    except RuntimeReloadRejected as error:
        raise MutationError(error.code, "The runtime reload request conflicts with the current operation or runtime identity.") from None
    except (OSError, sqlite3.Error, RuntimeShutdownError) as error:
        handler.logger.error("Runtime reload admission failed (%s)", type(error).__name__)
        raise MutationError("unavailable", "The durable runtime reload operation is unavailable.") from None
    return {"accepted": True, "operation_id": operation.operation_id}


def after_response(handler, operation_id: str) -> None:
    supervisor = handler.AD.runtime_supervisor
    context = handler.auth_context

    async def before_execute() -> None:
        if handler.AD is not supervisor.active:
            raise AuthenticationRequired
        await authorize(
            handler.AD.auth,
            context,
            ADMINISTRATOR,
            operation="stream.admin_runtime_reload.execute",
            source=handler.source,
        )

    supervisor.begin_reserved_reload(operation_id, before_execute)


def status(handler, data: object) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"operation_id"} or not isinstance(data["operation_id"], str) or not _IDENTIFIER.fullmatch(data["operation_id"]):
        raise MutationError("invalid_argument", "A valid runtime reload operation identifier is required.")
    supervisor = _supervisor(handler)
    owner = _owner(handler)
    try:
        operation = next((item.record() for item in supervisor.operations if item.id == data["operation_id"]), None)
        if operation is None:
            operation = supervisor.journal.get(data["operation_id"])
    except (OSError, sqlite3.Error, ValueError) as error:
        supervisor.journal_error = True
        handler.logger.error("Runtime reload reconciliation failed (%s)", type(error).__name__)
        raise MutationError("unavailable", "The durable runtime reload result is unavailable.") from None
    if operation is None or operation.owner_id != owner:
        return {
            "available": False,
            "process_id": supervisor.process_id,
            "outcome": "unknown",
            "diagnostic": "No accessible retained operation record exists; do not replay the reload request.",
        }
    return {"available": True, "process_id": supervisor.process_id, "operation": operation.public_data()}
