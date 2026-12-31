import asyncio
import traceback
from logging import Logger
from typing import TYPE_CHECKING

from .utils.log_context import LOG_EVENT_CONTEXT_KEY, log_event_processing

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


class ThreadAsync:
    """
    Module to translate from the thread world to the async world via queues
    """

    AD: "AppDaemon"
    logging: Logger
    name: str = "_thread_async"
    appq: asyncio.Queue

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.logger = ad.logging.get_child(self.name)
        self.appq = asyncio.Queue()

    def start(self) -> None:
        """Start the thread_async loop"""
        self.logger.debug("Starting thread_async loop")
        self.AD.create_task(self.loop(), name="thread_async loop")

    def stop(self):
        """Stops the thread/async loop by putting a sentinel value in the queue."""
        self.logger.debug("stop() called for thread_async")
        # Queue a fake event to make the loop wake up and exit
        self.appq.put_nowait({"stop": True})

    def clear(self) -> None:
        while not self.appq.empty():
            self.appq.get_nowait()

    async def loop(self):
        self.logger.debug("Starting thread_async loop")
        while not self.AD.stopping:
            args = None
            token = None
            try:
                match args := await self.appq.get():
                    case {"stop": True}:
                        self.logger.debug("thread_async loop stopped")
                        break
                    case {"function": function, "args": myargs, "kwargs": mykwargs}:
                        if self.AD.stopping:
                            self.logger.debug("Discarding queued bridge work during runtime shutdown")
                            break
                        if args.get(LOG_EVENT_CONTEXT_KEY):
                            token = log_event_processing.set(args[LOG_EVENT_CONTEXT_KEY])
                        self.logger.debug("thread_async loop, args=%s", args)
                        self.AD.create_task(function(*myargs, **mykwargs))
                    case _:
                        self.logger.warning("Unexpected args format: %s", args)
            except Exception:
                self.logger.error("-" * 60)
                self.logger.error("Unexpected error during thread_async() loop()")
                self.logger.error("args: %s", args)
                self.logger.error("-" * 60)
                self.logger.error(traceback.format_exc())
                self.logger.error("-" * 60)
            finally:
                if token is not None:
                    log_event_processing.reset(token)

    def call_async_no_wait(self, function, *args, **kwargs):
        self.AD.require_runtime_work()
        item = {"function": function, "args": args, "kwargs": kwargs}
        if levels := log_event_processing.get():
            item[LOG_EVENT_CONTEXT_KEY] = levels
        self.appq.put_nowait(item)
