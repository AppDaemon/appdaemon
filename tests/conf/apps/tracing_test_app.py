import asyncio
import threading
from typing import Any

from appdaemon.adapi import ADAPI


class TracingTestApp(ADAPI):
    """Calls a service from both a sync and an async callback for the same event."""

    def initialize(self):
        self.sync_done = threading.Event()
        self.async_done = asyncio.Event()
        self.register_service("tracing/work", self.work)
        self.listen_event(self.sync_callback, "trace_me")
        self.listen_event(self.async_callback, "trace_me")
        self.listen_event(self.failing_callback, "fail_me")
        self.listen_event(self.async_failing_callback, "fail_me")

    def work(self, namespace: str, domain: str, service: str, kwargs: dict[str, Any]) -> None:
        pass

    def sync_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        self.call_service("tracing/work", secret="hunter2")
        self.sync_done.set()

    async def async_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        await self.call_service("tracing/work", secret="hunter2")
        self.async_done.set()

    def failing_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        raise ValueError("broken app")

    async def async_failing_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        raise ValueError("broken app")
