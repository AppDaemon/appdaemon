from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from concurrent.futures import Future

    from .appdaemon import AppDaemon


class Futures:
    """Subsystem container for managing :class:`~asyncio.Future` objects
    """

    AD: "AppDaemon"
    """Reference to the top-level AppDaemon container object"""
    futures: dict[str , list[asyncio.Future | Future]]
    """Dictionary of futures registered by app name"""
    future_generations: dict[asyncio.Future | Future, str | None]

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.logger = self.AD.logging.get_child("_futures")
        self.futures = defaultdict(list)
        self.future_generations = {}

    def add_future(self, app_name: str, future: asyncio.Future | Future, objectid: str | None = None):
        """Add a future to the registry and a callback that removes itself from the registry after it finishes."""
        self.futures[app_name].append(future)
        self.future_generations[future] = objectid

        def safe_remove(f):
            try:
                self.futures[app_name].remove(f)
            except ValueError:
                pass
            self.future_generations.pop(f, None)

        future.add_done_callback(safe_remove)

        match future:
            case asyncio.Task() as task:
                self.AD.own_task(task)
                self.logger.debug(f"Registered a task for {app_name}: {task.get_name()}")
            case _:
                self.logger.debug(f"Registered a future for {app_name}: {future}")

    def cancel_future(self, future: asyncio.Future | Future):
        if not future.done() and not future.cancelled():
            if isinstance(future, asyncio.Task):
                self.logger.debug(f"Cancelling task {future.get_name()}")
            else:
                self.logger.debug(f"Cancelling future {future}")
            future.cancel()

    def cancel_futures(self, app_name: str, objectid: str | None = None):
        registered = self.futures.get(app_name, [])
        if objectid is None:
            futures = list(registered)
        else:
            futures = [
                future for future in registered
                if self.future_generations.get(future) == objectid
            ]
        for f in futures:
            try:
                registered.remove(f)
            except ValueError:
                pass
            self.cancel_future(f)
        if not registered:
            self.futures.pop(app_name, None)
