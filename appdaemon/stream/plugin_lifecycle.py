"""Managed-administrator plugin lifecycle operations."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from appdaemon.authorization import ADMINISTRATOR, AuthenticationRequired, authorize
from appdaemon.plugin_management import PluginLifecycleOperation
from appdaemon.stream.adstream import MutationError

_IDENTIFIER = re.compile(r"^[0-9a-f]{32}$")
_REVISION = re.compile(r"^[0-9a-f]{32}$")
_IMPACT = re.compile(r"^[0-9a-f]{64}$")
_REQUESTED = {"disconnect", "reconnect", "restart"}


def _operation_data(operation: PluginLifecycleOperation) -> dict[str, Any]:
    return {
        "operation_id": operation.id,
        "plugin": operation.target,
        "requested": operation.requested,
        "generation": operation.generation,
        "result_generation": operation.result_generation,
        "status": operation.status,
        "diagnostic": operation.diagnostic,
        "effects": operation.effects,
    }


def impact(handler, data: object) -> dict[str, Any]:
    if (
        not isinstance(data, dict)
        or not {"plugin", "action", "generation"} <= set(data)
        or set(data) - {"plugin", "action", "generation", "config_revision"}
        or not isinstance(data["plugin"], str)
        or not data["plugin"]
        or len(data["plugin"]) > 255
        or not isinstance(data["action"], str)
        or data["action"] not in _REQUESTED
        or (data["generation"] is not None and (not isinstance(data["generation"], str) or not _IDENTIFIER.fullmatch(data["generation"])))
        or (data.get("config_revision") is not None and (not isinstance(data["config_revision"], str) or not _REVISION.fullmatch(data["config_revision"])))
        or (data.get("impact_revision") is not None and (not isinstance(data["impact_revision"], str) or not _IMPACT.fullmatch(data["impact_revision"])))
    ):
        raise MutationError("invalid_argument", "A valid plugin lifecycle impact request is required.")

    name = data["plugin"]
    action = data["action"]
    generation = data["generation"]
    manager = handler.AD.plugins
    status = manager.get_plugin_status(name)
    if not status["registered"]:
        raise MutationError("not_found", "The configured plugin is unavailable.")
    if generation is not None and generation != status["generation"]:
        raise MutationError("stale", "Plugin execution changed.")
    config_revision = data.get("config_revision")
    if config_revision is not None and config_revision != status["config_revision"]:
        raise MutationError("stale", "Plugin configuration changed.")

    if action == "restart" and status["intent"] == "disconnected":
        raise MutationError("conflict", "Reconnect the plugin before restarting it.")

    plan = handler.AD.app_management.get_plugin_impact(name)
    if action in {"disconnect", "restart"}:
        snapshot = {
            "plugin": name,
            "generation": status["generation"],
            "action": action,
            "confirmed": plan["confirmed"],
            "uncertain": plan["uncertain"],
            "to_stop": plan["to_stop"],
        }
        return {
            "impact_revision": hashlib.sha256(
                json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "to_stop": plan["to_stop"],
            "confirmed": plan["confirmed"],
            "uncertain": plan["uncertain"],
        }

    snapshot_apps: set[str] = set()
    snapshot_apps |= handler.AD.app_management.stopped_plugin_apps.get(name, set())
    namespace = plan["namespace"]
    if isinstance(namespace, str):
        snapshot_apps |= handler.AD.app_management.stopped_plugin_apps.get(namespace, set())
    return {
        "impact_revision": hashlib.sha256(
            json.dumps({"plugin": name, "generation": status["generation"], "action": action}, sort_keys=True).encode()
        ).hexdigest(),
        "to_stop": [],
        "confirmed": [],
        "uncertain": [],
        "to_restore": sorted(snapshot_apps),
    }


async def submit(handler, data: object) -> dict[str, Any]:
    if (
        not isinstance(data, dict)
        or not {"operation_id", "plugin", "action", "generation"} <= set(data)
        or set(data) - {"operation_id", "plugin", "action", "generation", "config_revision", "impact_revision"}
        or not isinstance(data["operation_id"], str)
        or not _IDENTIFIER.fullmatch(data["operation_id"])
        or not isinstance(data["plugin"], str)
        or not data["plugin"]
        or len(data["plugin"]) > 255
        or not isinstance(data["action"], str)
        or data["action"] not in _REQUESTED
        or (data["generation"] is not None and (not isinstance(data["generation"], str) or not _IDENTIFIER.fullmatch(data["generation"])))
        or (data.get("config_revision") is not None and (not isinstance(data["config_revision"], str) or not _REVISION.fullmatch(data["config_revision"])))
    ):
        raise MutationError("invalid_argument", "A valid plugin lifecycle request is required.")

    context = handler.auth_context
    if context is None:
        raise AuthenticationRequired

    await authorize(
        handler.AD.auth,
        context,
        ADMINISTRATOR,
        operation="stream.admin_plugin_lifecycle.execute",
        source=handler.source,
    )

    manager = handler.AD.plugins
    name = data["plugin"]
    status = manager.get_plugin_status(name)
    if not status["registered"]:
        raise MutationError("not_found", "The configured plugin is unavailable.")
    generation = data["generation"]
    if generation is not None and generation != status["generation"]:
        raise MutationError("stale", "Plugin execution changed.")
    config_revision = data.get("config_revision")
    if config_revision is not None and config_revision != status["config_revision"]:
        raise MutationError("stale", "Plugin configuration changed.")

    action: Literal["disconnect", "reconnect", "restart"] = data["action"]
    if data.get("impact_revision") is not None:
        preview_request = {
            "plugin": name,
            "action": action,
            "generation": generation,
        }
        if config_revision is not None:
            preview_request["config_revision"] = config_revision
        preview = impact(handler, preview_request)
        if preview["impact_revision"] != data["impact_revision"]:
            raise MutationError("stale", "Plugin dependency impact changed.")
    operation = await manager.submit_plugin_lifecycle(
        name,
        action,
        generation=generation,
        operation_id=data["operation_id"],
    )
    return {"accepted": True, "operation_id": operation.id}


def status(ad, data: object) -> dict[str, Any]:
    if (
        not isinstance(data, dict)
        or set(data) != {"operation_id"}
        or not isinstance(data["operation_id"], str)
        or not _IDENTIFIER.fullmatch(data["operation_id"])
    ):
        raise MutationError("invalid_argument", "A valid plugin lifecycle operation identifier is required.")
    operation = ad.plugins.get_plugin_lifecycle_operation(data["operation_id"])
    if operation is None:
        return {"available": False}
    return {"available": True, "operation": _operation_data(operation)}
