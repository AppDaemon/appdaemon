"""Bounded runtime activity aggregation and admin sensor publication."""

import threading
from datetime import datetime, timezone
from time import monotonic_ns
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .appdaemon import AppDaemon

STATE_CHANGES, STATE_UPDATES, EVENTS, SERVICES, CALLBACK_DISPATCHES, CALLBACK_COMPLETIONS, STATE_EVENTS = range(7)

METRICS = (
    ("state_changes", "Existing entity state value changed.",
     "Non-admin namespaces; excludes entity and namespace lifecycle and refreshes."),
    ("state_updates", "Existing entity state value or attributes changed.",
     "Non-admin namespaces; excludes entity and namespace lifecycle and refreshes."),
    ("events", "A non-state, non-bookkeeping event was processed.",
     "Non-admin namespaces; excludes state_changed, __AD_ events and core lifecycle/registration events."),
    ("service_calls", "A registered service invocation was dispatched.",
     "All namespaces; includes internal and application calls, not successful completion."),
    ("callback_dispatches", "A non-silent callback was dispatched.",
     "Legacy callback accounting; excludes silent callbacks."),
    ("callback_completions", "A non-silent callback reached completion bookkeeping.",
     "Legacy callback accounting; excludes silent callbacks; not a success count."),
    ("state_events", "A state_changed event was eligible for stream notification.",
     "All namespaces; excludes core instrumentation publications, removals, malformed events and unchanged old/new payloads."),
)

BUCKET_NS = 100_000_000
WINDOW_NS = 10_000_000_000
BUCKET_COUNT = WINDOW_NS // BUCKET_NS + 1


class RuntimeActivity:
    """Aggregate activity in fixed monotonic time buckets."""

    def __init__(self, ad: "AppDaemon", clock: Callable[[], int] = monotonic_ns):
        self.AD = ad
        self.clock = clock
        self.logger = ad.logging.get_child("_runtime_activity")
        self.active = False
        self.degraded = False
        self.started_ns = 0
        self.lock = threading.Lock()
        self.expired_totals = [0] * len(METRICS)
        self.bucket_ids = [-1] * BUCKET_COUNT
        self.buckets = [[0] * len(METRICS) for _ in range(BUCKET_COUNT)]

    async def initialize(self) -> None:
        self.started_ns = self.clock()
        self.active = self.AD.admin_loop.enabled()
        status = "initializing" if self.active else "disabled"
        for name, definition, scope in METRICS:
            for suffix in ("total", "per_second"):
                await self.AD.state.add_entity("admin", f"sensor.activity_{name}_{suffix}", None, {
                    "definition": definition,
                    "unit_of_measurement": "occurrences/s" if suffix == "per_second" else "occurrences",
                    "target_window_seconds": 10,
                    "window_seconds": None,
                    "sampling_interval_seconds": self.AD.config.admin_delay.total_seconds(),
                    "last_sampled": None,
                    "collection_status": status,
                    "partial_window": None,
                    "scope": scope,
                })

    def record(self, metric: int, *, state_changed: bool = False) -> None:
        if not self.active:
            return
        with self.lock:
            bucket_id = self.clock() // BUCKET_NS
            slot = bucket_id % BUCKET_COUNT
            if self.bucket_ids[slot] != bucket_id:
                for index, count in enumerate(self.buckets[slot]):
                    self.expired_totals[index] += count
                self.bucket_ids[slot] = bucket_id
                self.buckets[slot] = [0] * len(METRICS)
            bucket = self.buckets[slot]
            bucket[metric] += 1
            if state_changed:
                bucket[STATE_CHANGES] += 1

    def record_state(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        if not self.active:
            return
        try:
            state_changed = old.get("state") != new.get("state")
            if state_changed or old.get("attributes", {}) != new.get("attributes", {}):
                self.record(STATE_UPDATES, state_changed=state_changed)
        except Exception:
            self.degraded = True
            self.logger.exception("Unable to compare state values for runtime activity")

    def snapshot(self) -> tuple[list[int], list[int], float]:
        with self.lock:
            now = self.clock()
            duration = min(WINDOW_NS, max(0, now - self.started_ns)) / 1_000_000_000
            earliest = (now - WINDOW_NS) // BUCKET_NS
            latest = now // BUCKET_NS
            totals = self.expired_totals.copy()
            counts = [0] * len(METRICS)
            for bucket_id, bucket in zip(self.bucket_ids, self.buckets):
                in_window = earliest <= bucket_id <= latest
                for index, count in enumerate(bucket):
                    totals[index] += count
                    if in_window:
                        counts[index] += count
            return totals, counts, duration

    async def publish(self) -> None:
        if not self.active:
            return
        totals, counts, duration = self.snapshot()
        timestamp = datetime.now(timezone.utc).isoformat()
        attributes = {
            "window_seconds": duration,
            "last_sampled": timestamp,
            "collection_status": "degraded" if self.degraded else "collecting" if duration >= 10 else "warming_up",
            "partial_window": duration < 10,
        }
        for index, (name, _, _) in enumerate(METRICS):
            await self.AD.state.set_state(
                "_runtime_activity", "admin", f"sensor.activity_{name}_total",
                state=totals[index], attributes=attributes, _silent=True,
            )
            rate = counts[index] / duration if duration > 0 else None
            await self.AD.state.set_state(
                "_runtime_activity", "admin", f"sensor.activity_{name}_per_second",
                state=rate, attributes=attributes, _silent=True,
            )

    async def mark_unavailable(self) -> None:
        self.active = False
        for name, _, _ in METRICS:
            for suffix in ("total", "per_second"):
                await self.AD.state.set_state(
                    "_runtime_activity", "admin", f"sensor.activity_{name}_{suffix}",
                    attributes={"collection_status": "unavailable"}, _silent=True,
                )
