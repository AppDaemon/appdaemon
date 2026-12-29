"""Allowlisted, read-only plugin inventory."""

import asyncio
from typing import Any

from appdaemon.plugin_management import PluginBase
from appdaemon.stream.app_inspection import _plain_string
from appdaemon.utils.file import read_config_file


def _counter(plugin: PluginBase, field: str) -> int | None:
    value = getattr(plugin, field, None)
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


async def inventory(ad) -> list[dict[str, Any]]:
    manager = ad.plugins
    config = await asyncio.to_thread(read_config_file, ad.config_file, resolve_references=False)
    root = config.get("appdaemon") if isinstance(config, dict) else None
    raw_plugins = root.get("plugins", {}) if isinstance(root, dict) else None
    if not isinstance(raw_plugins, dict) or any(_plain_string(name) is None for name in raw_plugins):
        raise ValueError("Plugin configuration provenance unavailable")
    if any(name not in raw_plugins or not isinstance(raw_plugins[name], dict) for name in manager.config):
        raise ValueError("Plugin configuration provenance unavailable")
    by_name = {
        entry["name"]: entry
        for entry in manager.plugin_objs.values()
        if isinstance(entry.get("name"), str) and isinstance(entry.get("object"), PluginBase)
    }
    result = []
    for name, cfg in manager.config.items():
        raw = raw_plugins[name]
        raw_type = _plain_string(raw.get("type"))
        safe_type = raw_type if raw_type is not None and raw_type.lower() == cfg.type else None
        raw_namespace = _plain_string(raw.get("namespace", "default"))
        raw_extra = raw.get("namespaces", [])
        safe_namespaces = None
        if (
            raw_namespace is not None
            and raw_namespace == cfg.namespace
            and isinstance(raw_extra, list)
            and all(_plain_string(value) is not None for value in raw_extra)
            and raw_extra == cfg.namespaces
        ):
            safe_namespaces = list(dict.fromkeys([raw_namespace, *raw_extra]))
        raw_disabled = raw.get("disable", False)
        safe_disabled = raw_disabled if type(raw_disabled) is bool and raw_disabled == cfg.disabled else None
        entry = by_name.get(name)
        plugin = entry["object"] if entry else None
        connection = None
        requests_sent = None
        updates_received = None
        if plugin is not None:
            plugin_type = (type(plugin).__module__, type(plugin).__name__)
            if plugin_type == ("appdaemon.plugins.hass.hassplugin", "HassPlugin"):
                connection = plugin.connect_event.is_set()
            elif plugin_type == ("appdaemon.plugins.mqtt.mqttplugin", "MqttPlugin"):
                connection = getattr(plugin, "mqtt_client").is_connected()
            if plugin_type in {
                ("appdaemon.plugins.hass.hassplugin", "HassPlugin"),
                ("appdaemon.plugins.mqtt.mqttplugin", "MqttPlugin"),
            }:
                requests_sent = _counter(plugin, "requests_sent")
                updates_received = _counter(plugin, "updates_recv")
        started = None
        if entry is not None:
            if entry["active"] is False:
                started = False
            elif cfg.namespace in manager.plugin_meta:
                started = True
        result.append({
            "name": name,
            "type": safe_type,
            "namespaces": safe_namespaces,
            "disabled": safe_disabled,
            "registered": entry is not None,
            "connected": connection,
            "started": started,
            "requests_sent": requests_sent,
            "updates_received": updates_received,
        })
    return result
