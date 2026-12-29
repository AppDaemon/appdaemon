"""Remove sensitive application and callback arguments from external data."""

from typing import Any


def has_state_arguments(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("attributes"), dict) and "args" in value["attributes"]


_CALLBACK_DOMAINS = frozenset({"scheduler_callback", "state_callback", "event_callback", "log_callback"})


def _argument_types(value: Any) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        return {}
    types = {str: "string", bool: "boolean", int: "number", float: "number", list: "array", dict: "object", type(None): "null"}
    return {key: {"type": types.get(type(item), "unknown")} for key, item in value.items() if isinstance(key, str)}


def external_entity(
    namespace: str, value: Any, identity: dict[str, str] | None = None, entity_id: str | None = None
) -> Any:
    if namespace != "admin" or not isinstance(value, dict):
        return value
    attributes = value.get("attributes")
    if not isinstance(attributes, dict):
        return value
    callback = entity_id is None or entity_id.partition(".")[0] in _CALLBACK_DOMAINS
    if "args" not in attributes and not (callback and "kwargs" in attributes):
        return value
    result = dict(value)
    safe_attributes = dict(attributes)
    if "args" in attributes:
        safe_attributes["args"] = dict(identity or {})
    if callback and "kwargs" in attributes:
        safe_attributes["kwargs"] = _argument_types(attributes["kwargs"])
    result["attributes"] = safe_attributes
    return result


def external_state_arguments(namespace: str, value: dict[str, Any]) -> dict[str, Any]:
    if namespace != "admin":
        return value
    result = {key: item for key, item in value.items() if key not in {"args", "kwargs"}}
    if isinstance(result.get("attributes"), dict):
        result["attributes"] = {key: item for key, item in result["attributes"].items() if key not in {"args", "kwargs"}}
    return result


def external_namespace(namespace: str, value: Any, identities: dict[str, dict[str, str]] | None = None) -> Any:
    if namespace != "admin" or not isinstance(value, dict):
        return value
    return {entity: external_entity(namespace, state, (identities or {}).get(entity), entity) for entity, state in value.items()}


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
    return external_entity(namespace, value, (identities or {}).get(entity_id), entity_id)


def external_change(change: dict[str, Any], identities: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    if change.get("namespace") != "admin" or "value" not in change:
        return change
    result = dict(change)
    if change.get("kind") == "namespace":
        result["value"] = external_namespace("admin", change["value"], identities)
    elif change.get("kind") == "upsert":
        result["value"] = external_entity("admin", change["value"], (identities or {}).get(change.get("entity_id")), change.get("entity_id"))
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
                data[key] = external_entity("admin", data[key], identity, data.get("entity_id"))
    elif "state" in data:
        data["state"] = external_entity("admin", data["state"], identity, data.get("entity_id"))
    return result
