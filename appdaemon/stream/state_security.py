"""Remove application configuration arguments from external state and events."""

from typing import Any


def has_state_arguments(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("attributes"), dict) and "args" in value["attributes"]


def external_entity(namespace: str, value: Any, identity: dict[str, str] | None = None) -> Any:
    if namespace != "admin" or not isinstance(value, dict):
        return value
    attributes = value.get("attributes")
    if not isinstance(attributes, dict) or "args" not in attributes:
        return value
    result = dict(value)
    result["attributes"] = {**attributes, "args": dict(identity or {})}
    return result


def external_state_arguments(namespace: str, value: dict[str, Any]) -> dict[str, Any]:
    if namespace != "admin":
        return value
    result = {key: item for key, item in value.items() if key != "args"}
    if isinstance(result.get("attributes"), dict):
        result["attributes"] = {key: item for key, item in result["attributes"].items() if key != "args"}
    return result


def external_namespace(namespace: str, value: Any, identities: dict[str, dict[str, str]] | None = None) -> Any:
    if namespace != "admin" or not isinstance(value, dict):
        return value
    return {entity: external_entity(namespace, state, (identities or {}).get(entity)) for entity, state in value.items()}


def external_state(
    value: Any,
    namespace: str | None = None,
    entity_id: str | None = None,
    identities: dict[str, dict[str, str]] | None = None,
) -> Any:
    if namespace is None:
        if not isinstance(value, dict):
            return value
        return {name: external_namespace(name, state, identities) for name, state in value.items()}
    if entity_id is None:
        return external_namespace(namespace, value, identities)
    return external_entity(namespace, value, (identities or {}).get(entity_id))


def external_change(change: dict[str, Any], identities: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    if change.get("namespace") != "admin" or "value" not in change:
        return change
    result = dict(change)
    if change.get("kind") == "namespace":
        result["value"] = external_namespace("admin", change["value"], identities)
    elif change.get("kind") == "upsert":
        result["value"] = external_entity("admin", change["value"], (identities or {}).get(change.get("entity_id")))
    return result


def external_event(event: dict[str, Any], identities: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    if event.get("namespace") != "admin" or not isinstance(event.get("data"), dict):
        return event
    event_type = event.get("event_type")
    if event_type in {"app_created", "app_edited"}:
        result = dict(event)
        result["data"] = {"app": event["data"].get("app")}
        return result
    if event_type not in {"state_changed", "__AD_ENTITY_ADDED"}:
        return event
    result = dict(event)
    data = dict(event["data"])
    result["data"] = data
    identity = (identities or {}).get(data.get("entity_id"))
    if event_type == "state_changed":
        for key in ("old_state", "new_state"):
            if key in data:
                data[key] = external_entity("admin", data[key], identity)
    elif "state" in data:
        data["state"] = external_entity("admin", data["state"], identity)
    return result
