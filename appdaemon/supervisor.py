"""Process-owned orchestration; runtime retirement remains AppDaemon's responsibility."""

import asyncio
import os
import sqlite3
from collections import deque
from collections.abc import Callable, Coroutine
from contextvars import Context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from logging import Logger
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from .appdaemon import AppDaemon
from .authorization import AuthenticationRequired, AuthorizationDenied
from .health import overall_status, readiness_checks
from .models.config.yaml import MainConfig
from .runtime import RuntimeShutdownError, ShutdownResult
from .runtime_journal import ReloadRecord, ReloadStage, ReloadStatus, RuntimeOperationJournal
from .utils.file.snapshot import sources_changed

T = TypeVar("T")


@dataclass(frozen=True)
class PreparedConfiguration:
    model: MainConfig
    sources: dict[Path, bytes]


@dataclass
class ReloadOperation:
    target_generation: str | None
    id: str = field(default_factory=lambda: uuid4().hex)
    status: ReloadStatus = "pending"
    stage: ReloadStage = "accepted"
    result_generation: str | None = None
    diagnostics: tuple[str, ...] = ()
    process_id: str = ""
    owner_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    _dispatch_started: bool = field(default=False, repr=False)
    _completion: asyncio.Future["ReloadOperation"] = field(repr=False, default_factory=lambda: asyncio.get_running_loop().create_future())

    def record(self) -> ReloadRecord:
        diagnostics = ["".join(character if character.isprintable() else " " for character in diagnostic[:512]) for diagnostic in self.diagnostics[:32]]
        if self.status in {"unsafe_shutdown", "cleanup_unsafe"}:
            diagnostics = ["Runtime retirement was unsafe; no conflicting replacement was activated. Consult the process log for resource diagnostics."]
        return ReloadRecord(
            operation_id=self.id,
            generation=self.target_generation,
            result_generation=self.result_generation,
            process_id=self.process_id,
            status=self.status,
            stage=self.stage,
            diagnostics=diagnostics,
            owner_id=self.owner_id,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )

    @property
    def operation_id(self) -> str:
        return self.id


class RuntimeLaunchError(RuntimeError):
    def __init__(self, diagnostic: str, retirement: ShutdownResult):
        super().__init__(diagnostic)
        self.retirement = retirement


class RuntimeReloadRejected(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class RuntimeSupervisor:
    def __init__(
        self,
        initial: PreparedConfiguration,
        prepare: Callable[[], PreparedConfiguration],
        initialize: Callable[[MainConfig], Coroutine[Any, Any, AppDaemon]],
        current_runtime: Callable[[], AppDaemon | None],
        logger: Logger,
        *,
        readiness_timeout: float = 300,
        on_stop: Callable[[asyncio.Task[ShutdownResult]], None] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        journal: RuntimeOperationJournal | None = None,
    ) -> None:
        self.initial = initial
        self.prepare = prepare
        self.initialize = initialize
        self.current_runtime = current_runtime
        self.logger = logger
        self.readiness_timeout = readiness_timeout
        self.on_stop = on_stop
        self.loop = loop if loop is not None else asyncio.get_running_loop()
        self.process_id = uuid4().hex
        self.journal = journal
        self.journal_error = False
        self.active: AppDaemon | None = None
        self.generation: str | None = None
        self.state = "created"
        self.operations: deque[ReloadOperation] = deque(maxlen=64)
        self._known_good: PreparedConfiguration | None = None
        self._transition: asyncio.Task[Any] | None = None
        self._operation: ReloadOperation | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[ShutdownResult] | None = None
        self._termination = asyncio.Event()
        self._launch_blocker: ShutdownResult | None = None
        self.utility_failure: BaseException | None = None

    def _task(self, coroutine: Coroutine[Any, Any, T], name: str) -> asyncio.Task[T]:
        return self.loop.create_task(coroutine, name=name, context=Context())

    async def start(self) -> AppDaemon:
        if self._termination.is_set() or self.state in {"unsafe", "failed", "stopped", "stopping", "reloading"}:
            raise RuntimeShutdownError("The supervisor cannot start during or after retirement")
        if self.state == "running":
            assert self.active is not None
            return self.active
        if self._start_task is None:
            if self._termination.is_set():
                raise RuntimeShutdownError("Process termination has already been requested")
            self.state = "initializing"
            self._start_task = self._task(self._start(), "supervisor startup")
            self._transition = self._start_task
        await asyncio.shield(self._start_task)
        if self._termination.is_set():
            raise RuntimeShutdownError("Process termination interrupted startup")
        assert self.active is not None
        return self.active

    async def _start(self) -> None:
        try:
            await self._launch(self.initial, require_ready=False)
        except RuntimeLaunchError as error:
            self.state = "failed" if error.retirement.safe else "unsafe"
            raise
        if self.active is not None and overall_status(readiness_checks(self.active)) != "fail":
            self._known_good = self.initial
        self.state = "running"

    async def _ready(self, model: MainConfig, *, require_ready: bool) -> AppDaemon:
        ad = await self.initialize(model.model_copy(deep=True))
        self.active = ad
        ad.runtime_supervisor = self
        ad._runtime_generation = self.generation
        ad.start()
        while not ad.utility.startup_complete:
            if ad.utility.loop_task.done():
                ad.utility.loop_task.result()
                raise RuntimeError("Utility loop exited before readiness")
            await asyncio.sleep(0.01)
        if overall_status(readiness_checks(ad)) == "fail":
            if require_ready:
                raise RuntimeError("Runtime readiness checks failed")
            self.logger.warning("Initial runtime is operational but not ready; preserving conventional degraded startup")
        return ad

    async def _launch(self, configuration: PreparedConfiguration, *, require_ready: bool = True) -> AppDaemon:
        self.generation = uuid4().hex
        initialization = self._task(self._ready(configuration.model, require_ready=require_ready), "supervisor runtime initialization")
        termination = self._task(self._termination.wait(), "supervisor termination wait")
        done, _ = await asyncio.wait({initialization, termination}, timeout=self.readiness_timeout, return_when=asyncio.FIRST_COMPLETED)
        if initialization in done and not self._termination.is_set():
            termination.cancel()
            await asyncio.gather(termination, return_exceptions=True)
            if not initialization.cancelled() and initialization.exception() is None and not self._termination.is_set():
                ad = initialization.result()
                if configuration.model.auth.mode in {"managed", "managed_legacy"}:
                    ad.utility.loop_task.add_done_callback(lambda task: self._utility_finished(ad, task), context=Context())
                return ad
        diagnostic = "process termination during initialization" if self._termination.is_set() else "runtime initialization timeout"
        if initialization.done() and not initialization.cancelled() and initialization.exception() is not None:
            diagnostic = f"runtime initialization failed ({type(initialization.exception()).__name__})"
        self.logger.error("%s", diagnostic)
        initialization.cancel()
        termination.cancel()
        await asyncio.gather(termination, return_exceptions=True)
        await asyncio.wait({initialization}, timeout=3)
        self.active = self.current_runtime()
        retirement = await self.active.stop() if self.active is not None else ShutdownResult("safe")
        if not initialization.done():
            retirement = ShutdownResult("unsafe", retirement.failures, (*retirement.outstanding, "runtime initialization task"))
            self._launch_blocker = retirement
        elif not initialization.cancelled():
            initialization.exception()
        raise RuntimeLaunchError(diagnostic, retirement)

    def _utility_finished(self, ad: AppDaemon, task: asyncio.Task[Any]) -> None:
        if ad is self.active and not ad.stopping and not task.cancelled() and task.exception() is not None and self.state == "running":
            self.utility_failure = task.exception()
            self.logger.error("Managed runtime utility loop failed; requesting conventional shutdown")
            self.request_stop()

    def _finish(self, operation: ReloadOperation, status: ReloadStatus, *diagnostics: str) -> ReloadOperation:
        operation.status = status
        operation.stage = "complete"
        operation.diagnostics += tuple(diagnostics)
        operation.result_generation = self.generation
        try:
            self._persist(operation)
        except RuntimeShutdownError:
            operation.status = "unknown"
            operation.diagnostics = ("A durable completion could not be established; do not replay the reload request",)
        if not operation._completion.done():
            operation._completion.set_result(operation)
        return operation

    def metadata(self) -> dict[str, Any]:
        return {"process_id": self.process_id, "generation": self.generation, "pid": os.getpid()}

    def _persist(self, operation: ReloadOperation) -> None:
        operation.process_id = operation.process_id or self.process_id
        operation.updated_at = datetime.now(timezone.utc)
        if self.journal is not None:
            if self.journal_error:
                raise RuntimeShutdownError("The durable runtime operation journal is unavailable")
            try:
                self.journal.store(operation.record())
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                self.journal_error = True
                self.logger.error("Runtime reload journal failed (%s); external reload is unavailable", type(error).__name__)
                raise RuntimeShutdownError("The durable runtime operation journal is unavailable") from error

    def reserve_reload(self, operation_id: str, generation: str, process_id: str, owner_id: str) -> ReloadOperation | ReloadRecord:
        """Reserve and durably acknowledge before the connection is retired."""
        if self.journal is None or self.journal_error:
            raise RuntimeShutdownError("Durable runtime reload is unavailable")
        try:
            previous = self.journal.get(operation_id)
        except (OSError, sqlite3.Error, ValueError) as error:
            self.journal_error = True
            self.logger.error("Runtime reload journal read failed (%s); external reload is unavailable", type(error).__name__)
            raise RuntimeShutdownError("The durable runtime operation journal is unavailable") from error
        if previous is not None:
            if previous.owner_id != owner_id or previous.generation != generation or previous.process_id != process_id:
                raise RuntimeReloadRejected("operation_conflict")
            return previous
        if generation != self.generation or process_id != self.process_id:
            raise RuntimeReloadRejected("stale_runtime")
        if self.state != "running" or self._termination.is_set():
            raise RuntimeReloadRejected("conflict")
        operation = ReloadOperation(generation, id=operation_id, owner_id=owner_id, process_id=self.process_id)
        self._persist(operation)
        self.operations.append(operation)
        self._operation = operation
        self.state = "reloading"
        return operation

    def begin_reserved_reload(self, operation_id: str, before_execute: Callable[[], Coroutine[Any, Any, None]]) -> None:
        operation = self._operation
        if operation is None or operation.id != operation_id or operation.status != "pending" or operation._dispatch_started:
            return
        operation._dispatch_started = True
        self._transition = self._task(self._authorized_reload(operation, before_execute), "supervisor reload")
        self._transition.add_done_callback(lambda task: self._transition_finished(task, operation), context=Context())

    async def _authorized_reload(self, operation: ReloadOperation, before_execute: Callable[[], Coroutine[Any, Any, None]]) -> None:
        try:
            await before_execute()
        except (AuthenticationRequired, AuthorizationDenied, SQLAlchemyError, OSError, RuntimeError) as error:
            self.logger.error("Runtime reload execution authorization failed (%s)", type(error).__name__)
            self.state = "running" if not self._termination.is_set() else "stopping"
            self._finish(operation, "rejected", "Current administrator authorization is required")
            return
        if operation._completion.done() or self._termination.is_set():
            return
        await self._reload(operation)

    def request_reload(self, *, expected_runtime: AppDaemon | None = None) -> ReloadOperation:
        """Accept without awaiting retirement, including from runtime-owned callbacks."""
        if expected_runtime is not None and expected_runtime is not self.active:
            operation = ReloadOperation(getattr(expected_runtime, "runtime_generation", None))
            self.operations.append(operation)
            return self._finish(operation, "stale", "originating runtime is no longer active")
        if (
            self._operation is not None
            and not self._operation._completion.done()
            and not self._termination.is_set()
            and (expected_runtime is None or self._operation.target_generation == self.generation)
        ):
            return self._operation
        operation = ReloadOperation(self.generation)
        self.operations.append(operation)
        if self._termination.is_set() or self.state != "running":
            return self._finish(operation, "conflict", f"supervisor is {self.state}")
        self.state = "reloading"
        self._operation = operation
        self._transition = self._task(self._reload(operation), "supervisor reload")
        self._transition.add_done_callback(lambda task: self._transition_finished(task, operation), context=Context())
        return operation

    def _transition_finished(self, task: asyncio.Task[Any], operation: ReloadOperation) -> None:
        if operation._completion.done():
            return
        self.state = "running" if self.active is not None and not self.active.stopping and not self._termination.is_set() else "unsafe"
        if task.cancelled():
            self.logger.error("Runtime reload coordination was cancelled; replacement is prohibited")
            self._finish(operation, "cancelled", "reload coordination was interrupted")
        elif (error := task.exception()) is not None:
            self.logger.error("Runtime reload coordination failed (%s)", type(error).__name__)
            self._finish(operation, "initialization_failed", f"coordination failed ({type(error).__name__})")

    async def wait(self, operation: ReloadOperation) -> ReloadOperation:
        if self.active is not None and asyncio.current_task() in self.active._runtime_tasks:
            raise RuntimeShutdownError("Runtime-owned work must hand off reload without awaiting its own retirement")
        return await asyncio.shield(operation._completion)

    async def _reload(self, operation: ReloadOperation) -> None:
        operation.status = "running"
        operation.stage = "preflight"
        self._persist(operation)
        try:
            configuration = self.prepare()
            if configuration.model.logs != self.initial.model.logs or configuration.model.appdaemon.uvloop != self.initial.model.appdaemon.uvloop:
                raise ValueError("Process-owned logging or event-loop configuration cannot change in-process")
        except Exception as error:
            self.logger.error("Runtime reload preflight rejected (%s)", type(error).__name__)
            self.state = "running"
            self._finish(operation, "rejected", f"configuration preflight failed ({type(error).__name__})")
            return
        if self._termination.is_set():
            self._finish(operation, "cancelled", "process termination takes precedence")
            return
        operation.stage = "retiring"
        self._persist(operation)
        assert self.active is not None
        retirement = await self.active.stop()
        if not retirement.safe:
            self.state = "unsafe"
            self._finish(operation, "unsafe_shutdown", *retirement.failures, *retirement.outstanding)
            return
        if self._termination.is_set():
            self._finish(operation, "cancelled", "process termination takes precedence")
            return
        operation.stage = "initializing"
        self._persist(operation)
        try:
            await self._launch(configuration)
        except RuntimeLaunchError as error:
            if not error.retirement.safe:
                self.state = "unsafe"
                self._finish(operation, "cleanup_unsafe", str(error), *error.retirement.failures, *error.retirement.outstanding)
                return
            if self._termination.is_set():
                self._finish(operation, "cancelled", str(error))
                return
            operation.diagnostics += (str(error),)
            if self._known_good is None:
                self.state = "failed"
                self._finish(operation, "initialization_failed", "no ready configuration is available for recovery")
                return
            operation.stage = "recovering"
            self._persist(operation)
            try:
                assert self._known_good is not None
                validated = MainConfig.model_validate(self._known_good.model.model_dump(mode="python", exclude_none=True))
                await self._launch(PreparedConfiguration(validated, self._known_good.sources))
            except (RuntimeLaunchError, ValueError) as recovery:
                if self._termination.is_set() and (not isinstance(recovery, RuntimeLaunchError) or recovery.retirement.safe):
                    self._finish(operation, "cancelled", "process termination interrupted recovery")
                    return
                self.state = "unsafe" if isinstance(recovery, RuntimeLaunchError) and not recovery.retirement.safe else "failed"
                diagnostics = (str(recovery),) if isinstance(recovery, RuntimeLaunchError) else ("known-good configuration is no longer valid",)
                if isinstance(recovery, RuntimeLaunchError):
                    diagnostics += (*recovery.retirement.failures, *recovery.retirement.outstanding)
                self._finish(operation, "cleanup_unsafe" if self.state == "unsafe" else "initialization_failed", *diagnostics)
                return
            self.state = "running"
            self._finish(operation, "recovered", "one recovery from the last ready configuration; requested reload failed")
            return
        if sources_changed(configuration.sources):
            operation.diagnostics += ("saved sources changed after preflight; using the validated snapshot",)
        self._known_good = configuration
        self.state = "running"
        diagnostics = ("runtime readiness has warnings",) if self.active is not None and overall_status(readiness_checks(self.active)) == "warn" else ()
        self._finish(operation, "succeeded", *diagnostics)

    def request_stop(self) -> asyncio.Task[ShutdownResult]:
        self._termination.set()
        if self._stop_task is None:
            self.state = "stopping"
            self._stop_task = self._task(self._stop(), "supervisor process shutdown")
            if self.on_stop is not None:
                self._stop_task.add_done_callback(self.on_stop, context=Context())
        return self._stop_task

    async def _stop(self) -> ShutdownResult:
        if self._operation is not None and self._operation.status == "pending":
            self._finish(self._operation, "cancelled", "Process termination takes precedence")
        if self._transition is not None and not self._transition.done():
            await asyncio.gather(asyncio.shield(self._transition), return_exceptions=True)
        self.active = self.current_runtime()
        result = await self.active.stop() if self.active is not None else ShutdownResult("safe")
        if self._launch_blocker is not None:
            result = self._launch_blocker
        self.state = "stopped" if result.safe else "unsafe"
        if result.safe and self.journal is not None:
            self.journal.close()
        return result

    async def stop(self) -> ShutdownResult:
        if self.active is not None and asyncio.current_task() in self.active._runtime_tasks:
            raise RuntimeShutdownError("Runtime-owned work must hand off process shutdown")
        return await asyncio.shield(self.request_stop())
