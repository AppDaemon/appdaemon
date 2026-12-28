"""Narrow, read-only registration metadata and guarded manual dispatch."""

import re
from datetime import datetime
from typing import Any

from appdaemon.authorization import authorize_runtime
from appdaemon.stream.adstream import MutationError

_HANDLE = re.compile(r"[0-9a-f]{32}\Z")
_INTERNAL_SCHEDULE_KEYS = frozenset({"__entity", "__state_handle", "__event_handle", "__log_handle"})


def _schedule_reason(ad, name: str, entry: dict[str, Any]) -> str | None:
    if not callable(entry.get("callback")) or _INTERNAL_SCHEDULE_KEYS.intersection(entry.get("kwargs", {})):
        return "internal_schedule"
    if ad.app_management.get_app_instance(name, entry.get("id")) is None:
        return "stale_application"
    return None


async def scheduler_clock(ad) -> dict[str, Any]:
    now = await ad.sched.get_now()
    realtime = ad.sched.realtime
    return {
        "scheduler_time": now.isoformat(),
        "mode": "realtime" if realtime else "simulated",
        "rate": 1 if realtime else None,
    }


async def snapshot(ad) -> dict[str, Any]:
    now = await ad.sched.get_now()
    scheduler = []
    for name, entries in ad.sched.schedule.items():
        for handle, entry in entries.items():
            timestamp = entry.get("timestamp")
            scheduler.append({
                "handle": handle,
                "app": name,
                "generation": entry["id"],
                "next_execution": timestamp.isoformat() if isinstance(timestamp, datetime) else None,
                "remaining_seconds": (timestamp - now).total_seconds() if isinstance(timestamp, datetime) else None,
                "schedule_type": entry.get("type"),
                "repeating": entry.get("repeat"),
                "reason": _schedule_reason(ad, name, entry),
            })
    callbacks = []
    async with ad.callbacks.callbacks_lock:
        for name, entries in ad.callbacks.callbacks.items():
            for handle, entry in entries.items():
                callbacks.append({
                    "handle": handle,
                    "app": name,
                    "generation": entry["id"],
                    "type": entry["type"],
                    "namespace": entry.get("namespace"),
                    "reason": "context_unavailable",
                })
    return {"scheduler_time": now.isoformat(), "scheduler": scheduler, "callbacks": callbacks}


def _request(data: object) -> tuple[str, str, str]:
    if not isinstance(data, dict) or set(data) != {"app", "handle", "generation"}:
        raise MutationError("invalid_argument", "A registration identity is required.")
    app, handle, generation = data["app"], data["handle"], data["generation"]
    if (
        not isinstance(app, str) or not app or len(app) > 256
        or not isinstance(handle, str) or not _HANDLE.fullmatch(handle)
        or not isinstance(generation, str) or not _HANDLE.fullmatch(generation)
    ):
        raise MutationError("invalid_argument", "Invalid registration identity.")
    return app, handle, generation


async def invoke(handler, kind: str, data: object, policy) -> dict[str, str]:
    app, handle, generation = _request(data)
    ad = handler.AD
    context = handler.auth_context
    await ad.auth.audit_manual_invocation(context, kind=kind, handle=handle, outcome="attempted", source=handler.source)
    outcome = "rejected"
    reason = "stale_registration"
    if kind == "scheduler":
        entry = ad.sched.schedule.get(app, {}).get(handle)
        if entry is not None and entry.get("id") == generation:
            reason = _schedule_reason(ad, app, entry)
            if reason is None:
                enqueue_attempted = False
                args = {
                    "id": handle, "name": app, "objectid": generation,
                    "type": "scheduler", "function": entry["callback"],
                    "pin_app": entry["pin_app"], "pin_thread": entry["pin_thread"],
                    "kwargs": entry["kwargs"],
                }

                def valid() -> bool:
                    nonlocal enqueue_attempted
                    accepted = (
                        ad.sched.schedule.get(app, {}).get(handle) is entry
                        and entry.get("id") == generation
                        and _schedule_reason(ad, app, entry) is None
                        and not handler._disconnected
                        and not getattr(handler, "_invalidated", False)
                        and authorize_runtime(ad.auth, context, policy)
                    )
                    enqueue_attempted = accepted
                    return accepted

                try:
                    dispatched = await ad.threading.dispatch_worker(app, args, before_enqueue=valid)
                    outcome = "queued" if dispatched is True else "rejected"
                    reason = "" if dispatched is True else "constraint_or_stale"
                except Exception:
                    handler.logger.exception("Manual scheduler dispatch failed")
                    if enqueue_attempted:
                        outcome, reason = "unknown", "dispatch_unconfirmed"
                    else:
                        outcome, reason = "rejected", "dispatch_failed"
    else:
        async with ad.callbacks.callbacks_lock:
            entry = ad.callbacks.callbacks.get(app, {}).get(handle)
            if entry is not None and entry.get("id") == generation:
                reason = "context_unavailable"
    await ad.auth.audit_manual_invocation(context, kind=kind, handle=handle, outcome=outcome, source=handler.source)
    return {"outcome": outcome, "reason": reason}
