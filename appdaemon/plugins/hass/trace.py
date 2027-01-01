"""Finds the trace a Home Assistant event belongs to."""

from contextlib import AbstractContextManager
from typing import Any

from appdaemon import tracing

ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def context_id_to_trace_id(context_id: Any) -> int | None:
    """Converts the ID of a Home Assistant context to a trace ID. They are ULIDs, which are also 128 bits.

    Returns:
        ``None`` if it isn't a ULID
    """
    if not isinstance(context_id, str) or len(context_id) != 26:
        return None
    value = 0
    for char in context_id.upper():
        if (digit := ULID_ALPHABET.find(char)) < 0:
            return None
        value = value << 5 | digit
    return value if 0 < value < 1 << 128 else None


def hass_event_context(event: dict[str, Any]) -> AbstractContextManager[None]:
    """Context for processing an event from Home Assistant.

    Home Assistant doesn't send a ``traceparent`` in its contexts, but it's used if that changes. An automation can already
    put one in the data of its own events. Otherwise the ID of the context becomes the trace ID.
    """
    if not tracing.enabled():
        return tracing.event_context()

    hass_context = event.get("context")
    hass_context = hass_context if isinstance(hass_context, dict) else {}
    return tracing.event_context(
        hass_context,
        event.get("data"),
        trace_id=context_id_to_trace_id(hass_context.get("id")),
        attributes={
            f"homeassistant.context.{key}": value
            for key in ("id", "parent_id")
            if isinstance(value := hass_context.get(key), str)
        },
    )
