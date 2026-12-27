import asyncio
from contextlib import suppress
from logging import Logger
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


class AdminLoop:
    """Core-owned periodic collection of the existing admin namespace statistics."""

    AD: "AppDaemon"
    """Reference to the AppDaemon container object
    """
    logger: Logger
    """Standard python logger named ``AppDaemon._admin_loop``
    """
    name: str = "_admin_loop"

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.logger = ad.logging.get_child(self.name)
        self.task: asyncio.Task | None = None
        self.legacy_stats_update: Any = "realtime"

    def configure_legacy(self, admin: dict[str, Any] | None, old_admin: dict[str, Any] | None) -> None:
        selected = old_admin if old_admin is not None else admin
        self.legacy_stats_update = selected.get("stats_update", "realtime") if selected is not None else "realtime"

    def enabled(self) -> bool:
        return (
            self.AD.config.stats_update != "none"
            and self.legacy_stats_update != "none"
            and getattr(self.AD.http, "stats_update", "realtime") != "none"
        )

    def start(self) -> None:
        if self.task is None and self.enabled() and not self.AD.stopping:
            self.task = self.AD.loop.create_task(self.loop(), name="admin loop")
            self.task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self.logger.error("Statistics collection stopped unexpectedly", exc_info=error)

    async def stop(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    async def loop(self):
        """Handles calling :meth:`~.threading.Threading.get_callback_update` and :meth:`~.threading.Threading.get_q_update`"""
        try:
            while not self.AD.stopping:
                if self.enabled() and self.AD.sched is not None:
                    await self.AD.threading.get_callback_update()
                    await self.AD.threading.get_q_update()
                    await self.AD.activity.publish()

                await self.AD.utility.sleep(self.AD.config.admin_delay.total_seconds(), timeout_ok=True)
        except Exception:
            self.logger.exception("Statistics collection stopped unexpectedly")
            try:
                await self.AD.activity.mark_unavailable()
            except Exception:
                self.logger.exception("Unable to mark runtime activity unavailable")
            raise
