import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress


class Housekeeping:
    """Run registered asynchronous maintenance operations serially."""

    def __init__(self, logger: logging.Logger, *, interval: float = 3600) -> None:
        self.logger = logger
        self.interval = interval
        self._operations: list[tuple[str, Callable[[], Awaitable[int]]]] = []
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    def register(self, name: str, operation: Callable[[], Awaitable[int]]) -> None:
        self._operations.append((name, operation))

    async def run_once(self) -> None:
        async with self._lock:
            for name, operation in self._operations:
                try:
                    count = await operation()
                    if count:
                        self.logger.info("Housekeeping %s removed %d records", name, count)
                except Exception as error:
                    self.logger.error("Housekeeping %s failed (%s)", name, type(error).__name__)

    async def start(self) -> None:
        await self.run_once()
        self._task = asyncio.create_task(self._run(), name="housekeeping")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            await self.run_once()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
