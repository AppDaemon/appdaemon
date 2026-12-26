"""Internal ordered state-feed subscriptions."""

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable
from uuid import uuid4

from appdaemon.utils import convert_json


MAX_BUFFERED_BYTES = 4 * 1024 * 1024


@dataclass(eq=False)
class StateFeedSubscription:
    queue: asyncio.Queue[tuple[dict[str, Any], int]]
    invalidate: Callable[[str], None]
    queued_bytes: int = 0

    async def get(self):
        change, size = await self.queue.get()
        self.queued_bytes -= size
        return change


class StateFeed:
    def __init__(self, logger):
        self.epoch = uuid4().hex
        self.revision = 0
        self._subscriptions: set[StateFeedSubscription] = set()
        self.logger = logger

    def subscribe(self, state, invalidate):
        snapshot = {namespace: deepcopy(dict(entities)) for namespace, entities in state.items()}
        subscription = StateFeedSubscription(asyncio.Queue(maxsize=128), invalidate)
        self._subscriptions.add(subscription)
        return subscription, {"epoch": self.epoch, "revision": self.revision, "state": snapshot}

    def unsubscribe(self, subscription):
        self._subscriptions.discard(subscription)

    def publish(self, kind, namespace, *, entity_id=None, value=None):
        self.revision += 1
        if not self._subscriptions:
            return
        try:
            change = {"epoch": self.epoch, "revision": self.revision, "kind": kind, "namespace": namespace}
            if entity_id is not None:
                change["entity_id"] = entity_id
            if kind in ("namespace", "upsert"):
                change["value"] = deepcopy(dict(value) if kind == "namespace" else value)
            serialized = convert_json(change)
            size = len(serialized.encode("utf-8"))
            change = json.loads(serialized)
        except Exception as error:
            self.logger.error("State feed could not prepare a change: %s", type(error).__name__)
            for subscription in tuple(self._subscriptions):
                self.unsubscribe(subscription)
                subscription.invalidate("state_feed_resync")
            return
        for subscription in tuple(self._subscriptions):
            try:
                if subscription.queued_bytes + size > MAX_BUFFERED_BYTES:
                    raise asyncio.QueueFull
                subscription.queue.put_nowait((change, size))
                subscription.queued_bytes += size
            except asyncio.QueueFull:
                self.unsubscribe(subscription)
                subscription.invalidate("state_feed_resync")
