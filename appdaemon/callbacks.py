import asyncio
from logging import Logger
from typing import TYPE_CHECKING, Any

from .utils.functools import get_kwargs

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


class Callbacks:
    """Container for storing callbacks. Modified by :class:`~.events.Events` and :class:`~.state.State`"""

    AD: "AppDaemon"
    """Reference to the AppDaemon container object
    """
    logger: Logger
    """Standard python logger named ``AppDaemon._callbacks``
    """
    diag: Logger
    """Standard python logger named ``Diag``
    """

    callbacks: dict[str, dict[str, dict[str, Any]]]

    def __init__(self, ad: "AppDaemon"):
        self.AD = ad
        self.callbacks = {}
        self.callbacks_lock = asyncio.Lock()
        self.logger = ad.logging.get_child("_callbacks")
        self.diag = ad.logging.get_diag()

    #
    # Diagnostic
    #

    async def dump_callbacks(self):
        """Dumps info about the callbacks to the ``Diag`` log"""
        async with self.callbacks_lock:
            if self.callbacks == {}:
                self.diag.info("No callbacks")
            else:
                self.diag.info("--------------------------------------------------")
                self.diag.info("Callbacks")
                self.diag.info("--------------------------------------------------")
                for name in self.callbacks.keys():
                    self.diag.info("%s:", name)
                    for uuid_ in self.callbacks[name]:
                        self.diag.info("  %s = %s", uuid_, self.callbacks[name][uuid_])
                self.diag.info("--------------------------------------------------")

    async def get_callback_entries(self, type="all"):
        callbacks = {}
        async with self.callbacks_lock:
            for name in self.callbacks.keys():
                for uuid_ in self.callbacks[name]:
                    if self.callbacks[name][uuid_]["type"] == type or type == "all":
                        if name not in callbacks:
                            callbacks[name] = {}
                        callbacks[name][str(uuid_)] = {}
                        if "entity" in self.callbacks[name][uuid_]:
                            if self.callbacks[name][uuid_]["entity"] is None:
                                callbacks[name][str(uuid_)]["entity"] = "None"
                            else:
                                callbacks[name][str(uuid_)]["entity"] = self.callbacks[name][uuid_]["entity"]
                        else:
                            callbacks[name][str(uuid_)]["entity"] = "None"
                        if "event" in self.callbacks[name][uuid_]:
                            callbacks[name][str(uuid_)]["event"] = self.callbacks[name][uuid_]["event"]
                        else:
                            callbacks[name][str(uuid_)]["event"] = "None"
                        callbacks[name][str(uuid_)]["type"] = self.callbacks[name][uuid_]["type"]
                        callbacks[name][str(uuid_)]["kwargs"] = ""
                        callbacks[name][str(uuid_)]["kwargs"] = get_kwargs(self.callbacks[name][uuid_]["kwargs"])

                        callbacks[name][str(uuid_)]["function"] = self.callbacks[name][uuid_]["function"].__name__
                        callbacks[name][str(uuid_)]["name"] = self.callbacks[name][uuid_]["name"]
                        callbacks[name][str(uuid_)]["pin_app"] = (
                            "True" if self.callbacks[name][uuid_]["pin_app"] is True else "False"
                        )
                        callbacks[name][str(uuid_)]["pin_thread"] = (
                            self.callbacks[name][uuid_]["pin_thread"]
                            if self.callbacks[name][uuid_]["pin_thread"] is not None
                            else "None"
                        )
        return callbacks

    async def clear_callbacks(self, name: str, objectid: str | None = None) -> None:
        async with self.callbacks_lock:
            registered = self.callbacks.get(name)
            if registered is None:
                return
            if objectid is None:
                callbacks = self.callbacks.pop(name)
            else:
                callbacks = {
                    handle: info
                    for handle, info in registered.items()
                    if info.get("id") == objectid
                }
                for handle in callbacks:
                    registered.pop(handle)
                if not registered:
                    self.callbacks.pop(name, None)
            if callbacks:
                self.logger.debug("Clearing callbacks for %s", name)
                for cid, info in callbacks.items():
                    match info:
                        case {"type": "event"}:
                            await self.AD.state.remove_entity("admin", f"event_callback.{cid}")
                        case {"type": "state"}:
                            await self.AD.state.remove_entity("admin", f"state_callback.{cid}")
                        case {"type": "log"}:
                            await self.AD.state.remove_entity("admin", f"log_callback.{cid}")
