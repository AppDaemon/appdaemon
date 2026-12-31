"""Runtime-owned resources and explicit retirement results."""

import sys
from _thread import LockType
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import RLock, Thread
from typing import TYPE_CHECKING, Any, Callable, Literal, TypeVar

T = TypeVar("T")

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


@dataclass(frozen=True)
class ShutdownResult:
    status: Literal["safe", "unsafe"]
    failures: tuple[str, ...] = ()
    outstanding: tuple[str, ...] = ()

    @property
    def safe(self) -> bool:
        return self.status == "safe"


class RuntimeShutdownError(RuntimeError):
    pass


class RuntimeConstructionError(RuntimeShutdownError):
    def __init__(self, runtime: "AppDaemon") -> None:
        self.runtime = runtime
        super().__init__("AppDaemon construction failed; the captured partial runtime requires retirement")


class RuntimeExecutor(ThreadPoolExecutor):
    _threads: set[Thread]
    _shutdown_lock: LockType

    def __init__(self, max_workers: int, admission: Callable[[], None]) -> None:
        self._admission = admission
        super().__init__(max_workers=max_workers)

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        self._admission()
        return super().submit(fn, *args, **kwargs)

    @property
    def live_threads(self) -> tuple[Thread, ...]:
        # ThreadPoolExecutor has no public completion barrier for wait=False.
        with self._shutdown_lock:
            return tuple(thread for thread in self._threads if thread.is_alive())


class RuntimeImportPaths:
    _lock = RLock()
    _owners: dict[str, tuple[str | None, int]] = {}

    def __init__(self) -> None:
        self.paths: set[str] = set()

    def add(self, path: str) -> None:
        with self._lock:
            if path in self.paths:
                return
            if path in self._owners:
                entry, count = self._owners[path]
            else:
                entry, count = (None if path in sys.path else path), 0
                if entry is not None:
                    sys.path.insert(0, entry)
            self._owners[path] = entry, count + 1
            self.paths.add(path)

    def close(self) -> None:
        with self._lock:
            for path in self.paths:
                entry, count = self._owners[path]
                if count > 1:
                    self._owners[path] = entry, count - 1
                    continue
                del self._owners[path]
                if entry is not None:
                    for index, value in enumerate(sys.path):
                        if value is entry:
                            sys.path.pop(index)
                            break
            self.paths.clear()
