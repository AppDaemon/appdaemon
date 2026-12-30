"""Administrator-only application lifecycle requests and operation inspection."""

import re
from typing import Any, Literal

from appdaemon.app_management import LifecycleRequestRejected
from appdaemon.authorization import ADMINISTRATOR, AuthenticationRequired, authorize
from appdaemon.models.internal.app_management import LifecycleOperation
from appdaemon.stream.adstream import MutationError

_IDENTIFIER = re.compile(r"^[0-9a-f]{32}$")
_IMPACT_REVISION = re.compile(r"^[0-9a-f]{64}$")
_REQUESTED = {"start", "stop", "restart"}


def _operation_data(operation: LifecycleOperation) -> dict[str, Any]:
    return {
        "operation_id": operation.id,
        "app": operation.target,
        "requested": operation.requested,
        "generation": operation.generation,
        "result_generation": operation.result_generation,
        "status": operation.status,
        "diagnostic": operation.diagnostic,
        "effects": [
            {
                "app": effect.app,
                "requested": effect.requested,
                "status": effect.status,
                "diagnostic": effect.diagnostic,
            }
            for effect in operation.effects
        ],
    }


async def impact(handler, data: object) -> dict[str, Any]:
    if (
        not isinstance(data, dict)
        or set(data) != {"app", "action", "generation", "config_revision"}
        or not isinstance(data["app"], str)
        or not data["app"]
        or len(data["app"]) > 255
        or not isinstance(data["action"], str)
        or data["action"] not in _REQUESTED
        or (data["generation"] is not None and (not isinstance(data["generation"], str) or not _IDENTIFIER.fullmatch(data["generation"])))
        or not isinstance(data["config_revision"], str)
        or not _IDENTIFIER.fullmatch(data["config_revision"])
    ):
        raise MutationError("invalid_argument", "A valid application lifecycle impact request is required.")
    manager = handler.AD.app_management
    app_name = data["app"]
    requested = data["action"]
    try:
        manager._validate_lifecycle_request(
            app_name,
            requested,
            data["generation"],
            data["config_revision"],
            validate_impact=False,
        )
        plan = manager.get_lifecycle_impact(app_name, requested)
    except LifecycleRequestRejected as error:
        raise MutationError(error.code, str(error)) from None
    return {
        "impact_revision": plan["impact_revision"],
        "to_stop": plan["to_stop"],
        "to_restore": plan["to_restore"],
        "conditional_restore": plan["conditional_restore"],
        "target_blocked_by": plan["target_blocked_by"],
    }


async def submit(handler, data: object) -> dict[str, Any]:
    if (
        not isinstance(data, dict)
        or not {"operation_id", "app", "action", "generation", "config_revision"} <= set(data)
        or set(data) - {"operation_id", "app", "action", "generation", "config_revision", "impact_revision"}
        or not isinstance(data["operation_id"], str)
        or not _IDENTIFIER.fullmatch(data["operation_id"])
        or not isinstance(data["app"], str)
        or not data["app"]
        or len(data["app"]) > 255
        or not isinstance(data["action"], str)
        or data["action"] not in _REQUESTED
        or (data["generation"] is not None and (not isinstance(data["generation"], str) or not _IDENTIFIER.fullmatch(data["generation"])))
        or not isinstance(data["config_revision"], str)
        or not _IDENTIFIER.fullmatch(data["config_revision"])
        or (data.get("impact_revision") is not None and (not isinstance(data["impact_revision"], str) or not _IMPACT_REVISION.fullmatch(data["impact_revision"])))
    ):
        raise MutationError("invalid_argument", "A valid application lifecycle request is required.")
    if not handler.AD.apps_enabled:
        raise MutationError("not_found", "The configured application is unavailable.")

    app_name = data["app"]
    operation_id = data["operation_id"]
    action = data["action"]
    if action == "start":
        requested: Literal["start", "stop", "restart"] = "start"
    elif action == "stop":
        requested = "stop"
    else:
        requested = "restart"
    generation = data["generation"]
    config_revision = data["config_revision"]
    impact_revision = data.get("impact_revision")
    context = handler.auth_context
    if context is None:
        raise AuthenticationRequired

    async def audit(outcome: str) -> None:
        await handler.AD.auth.audit_app_lifecycle(
            context,
            app=app_name,
            operation_id=operation_id,
            requested=requested,
            outcome=outcome,
            source=handler.source,
        )

    async def before_execute() -> None:
        await authorize(
            handler.AD.auth,
            context,
            ADMINISTRATOR,
            operation="stream.admin_app_lifecycle.execute",
            source=handler.source,
        )

    try:
        operation = await handler.AD.app_management.submit_lifecycle_operation(
            app_name,
            requested,
            generation,
            config_revision,
            operation_id,
            impact_revision=impact_revision,
            origin="Admin stream",
            before_execute=before_execute,
            on_accepted=lambda: audit("accepted"),
            on_complete=lambda result: audit(result.status),
        )
    except LifecycleRequestRejected as error:
        await audit(error.code)
        raise MutationError(error.code, str(error)) from None
    return {"accepted": True, "operation_id": operation.id}


def status(ad, data: object) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"operation_id"} or not isinstance(data["operation_id"], str) or not _IDENTIFIER.fullmatch(data["operation_id"]):
        raise MutationError("invalid_argument", "A valid lifecycle operation identifier is required.")
    operation = ad.app_management.get_lifecycle_operation(data["operation_id"])
    if operation is None:
        return {"available": False}
    return {"available": True, "operation": _operation_data(operation)}
