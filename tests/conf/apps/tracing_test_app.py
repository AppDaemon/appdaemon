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
        self.listen_event(self.another_callback, "another_event")
        self.listen_event(self.set_timer, "set_timer")
        self.listen_event(self.start_sequence, "start_sequence")
        if message := self.args.get("message"):
            self.log(message)
        if self.args.get("task"):
            self.create_task(self.long_task())
        if self.args.get("repeat"):
            self.run_every(self.timer_callback, "now", 0.2)
        if self.args.get("fail"):
            raise ValueError("broken initialize")

    def work(self, namespace: str, domain: str, service: str, kwargs: dict[str, Any]) -> None:
        pass

    def sync_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        self.call_service("tracing/work", secret="hunter2")
        self.sync_done.set()

    async def async_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        await self.fire_event("another_event")
        await self.call_service("tracing/work", secret="hunter2")
        self.async_done.set()

    async def long_task(self) -> None:
        await self.call_service("tracing/work")

    def set_timer(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        handle = self.run_in(self.timer_callback, 0.3)
        if data.get("reset"):
            self.reset_timer(handle)

    def another_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        pass

    def timer_callback(self, **kwargs: Any) -> None:
        pass

    def start_sequence(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        self.run_sequence(data["sequence"])

    def failing_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        raise ValueError("broken app")

    async def async_failing_callback(self, event_type: str, data: dict[str, Any], **kwargs: Any) -> None:
        raise ValueError("broken app")
