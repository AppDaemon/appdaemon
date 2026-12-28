"""Bounded in-memory history and wakeups for structured logging."""

import asyncio
import datetime
import json
import logging
import threading
import traceback
from collections import deque
from uuid import uuid4


class LogHistory:
    def __init__(self, max_records=4000, max_bytes=4 * 1024 * 1024):
        self.epoch = uuid4().hex
        self.max_records = max_records
        self.max_bytes = max_bytes
        self._records = deque()
        self._bytes = 0
        self._sequence = 0
        self._evicted = 0
        self._lost = 0
        self._last_loss = 0
        self._lock = threading.RLock()
        self._subscribers = set()

    def append(self, source, record):
        message = record.getMessage()
        exception = ""
        if record.exc_info:
            parts = traceback.TracebackException(*record.exc_info, capture_locals=False).format()
            for part in parts:
                exception += part[: max(0, 12000 - len(exception))]
                if len(exception) >= 12000:
                    break
        stack = record.stack_info or ""
        truncated = len(message) > 12000 or len(exception) >= 12000 or len(stack) > 8000 or len(record.name) > 1024
        entry = {
            "source": source,
            "timestamp": datetime.datetime.fromtimestamp(record.created, datetime.timezone.utc).isoformat(),
            "level": record.levelname[:128],
            "logger": record.name[:1024],
            "message": message[:12000],
            "exception": exception,
            "stack": stack[:8000],
            "truncated": truncated,
        }
        with self._lock:
            self._sequence += 1
            entry["sequence"] = self._sequence
            size = len(json.dumps(entry, ensure_ascii=True).encode("ascii"))
            self._records.append((entry, size))
            self._bytes += size
            while len(self._records) > self.max_records or self._bytes > self.max_bytes:
                _, removed = self._records.popleft()
                self._bytes -= removed
                self._evicted += 1
            self._wake_subscribers()

    def failed(self):
        with self._lock:
            self._sequence += 1
            self._lost += 1
            self._last_loss = self._sequence
            self._wake_subscribers()

    def _wake_subscribers(self):
        for subscriber in tuple(self._subscribers):
            if not subscriber.pending:
                subscriber.pending = True
                try:
                    subscriber.loop.call_soon_threadsafe(subscriber.event.set)
                except RuntimeError:
                    self._subscribers.discard(subscriber)

    def subscribe(self, epoch=None, after=None):
        subscriber = LogHistorySubscription(self, asyncio.get_running_loop())
        with self._lock:
            self._subscribers.add(subscriber)
            snapshot = self._snapshot(epoch, after)
        return subscriber, snapshot

    def unsubscribe(self, subscriber):
        with self._lock:
            self._subscribers.discard(subscriber)

    def _snapshot(self, epoch, after):
        first = self._records[0][0]["sequence"] if self._records else self._sequence + 1
        gap = (epoch is not None and epoch != self.epoch) or (after is not None and (after < first - 1 or after > self._sequence))
        if after is None:
            gap = self._evicted > 0 or self._lost > 0
        elif after < self._last_loss:
            gap = True
        if gap or after is None:
            after = first - 1
        return {
            "epoch": self.epoch,
            "sequence": self._sequence,
            "records": [entry for entry, _ in self._records if entry["sequence"] > after],
            "gap": gap,
            "evicted": self._evicted,
        }


class LogHistorySubscription:
    def __init__(self, history, loop):
        self.history = history
        self.loop = loop
        self.event = asyncio.Event()
        self.pending = False

    async def get(self, epoch, after):
        await self.event.wait()
        self.event.clear()
        with self.history._lock:
            self.pending = False
            return self.history._snapshot(epoch, after)


class HistoryHandler(logging.Handler):
    def __init__(self, history, source):
        super().__init__()
        self.history = history
        self.source = source

    def emit(self, record):
        try:
            self.history.append(self.source, record)
        except Exception:
            self.history.failed()
            self.handleError(record)
