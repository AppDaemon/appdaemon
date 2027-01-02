import asyncio
import logging
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import pytest
from appdaemon.models.config.log import AppDaemonLogConfig
from appdaemon.models.config.yaml import MainConfig
from appdaemon.runtime import ShutdownResult
from appdaemon.runtime_journal import RuntimeOperationJournal
from appdaemon.stream.runtime_lifecycle import status as runtime_status
from appdaemon.supervisor import PreparedConfiguration, RuntimeSupervisor


def supervisor_fixture(tmp_path, *, durable=False):
    config_file = tmp_path / "appdaemon.yaml"
    config_file.touch()
    model = MainConfig.model_validate(
        {
            "appdaemon": {
                "latitude": 0,
                "longitude": 0,
                "elevation": 0,
                "time_zone": "UTC",
                "app_dir": str(tmp_path),
                "config_dir": tmp_path,
                "config_file": config_file,
                "disable_apps": True,
            }
        }
    )
    owner = {}
    configuration = PreparedConfiguration(model, {})

    async def initialize(_model):
        ad = SimpleNamespace(
            utility=SimpleNamespace(startup_complete=True),
            stopping=False,
            apps_enabled=False,
            plugins=SimpleNamespace(config={}),
            _runtime_tasks=set(),
        )
        ad.start = lambda: None

        async def stop():
            ad.stopping = True
            return ShutdownResult("safe")

        ad.stop = stop
        owner["ad"] = ad
        return ad

    return RuntimeSupervisor(
        configuration,
        lambda: configuration,
        initialize,
        lambda: owner.get("ad"),
        logging.getLogger("supervisor test"),
        journal=RuntimeOperationJournal(tmp_path) if durable else None,
    )


async def authorized():
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_durable_reservation_is_idempotent_and_waits_for_response_handoff(tmp_path):
    supervisor = supervisor_fixture(tmp_path, durable=True)
    old = await supervisor.start()
    operation_id = uuid4().hex
    operation = supervisor.reserve_reload(operation_id, supervisor.generation, supervisor.process_id, "owner")
    previous = supervisor.reserve_reload(operation_id, supervisor.generation, supervisor.process_id, "owner")
    assert previous.operation_id == operation.id and previous.status == "pending"
    assert supervisor.journal.get(operation_id).status == "pending"
    assert not old.stopping and supervisor._transition.done()
    with pytest.raises(ValueError, match="conflict"):
        supervisor.reserve_reload(uuid4().hex, supervisor.generation, supervisor.process_id, "owner")
    with pytest.raises(ValueError, match="operation_conflict"):
        supervisor.reserve_reload(operation_id, supervisor.generation, supervisor.process_id, "another owner")
    supervisor.begin_reserved_reload(operation_id, authorized)
    transition = supervisor._transition
    supervisor.begin_reserved_reload(operation_id, authorized)
    assert supervisor._transition is transition
    result = await asyncio.wait_for(supervisor.wait(operation), 5)
    assert result.status == "succeeded" and supervisor.active is not old
    assert supervisor.journal.get(operation_id).status == "succeeded"
    assert "owner_id" not in supervisor.journal.get(operation_id).public_data()
    assert supervisor.reserve_reload(operation_id, result.target_generation, supervisor.process_id, "owner").status == "succeeded"
    with pytest.raises(ValueError, match="stale_runtime"):
        supervisor.reserve_reload(uuid4().hex, result.target_generation, supervisor.process_id, "owner")
    assert (await supervisor.stop()).safe


@pytest.mark.asyncio
async def test_rejected_authorization_and_termination_do_not_execute_reserved_reload(tmp_path):
    supervisor = supervisor_fixture(tmp_path, durable=True)
    old = await supervisor.start()
    operation = supervisor.reserve_reload(uuid4().hex, supervisor.generation, supervisor.process_id, "owner")

    async def denied():
        raise PermissionError("private credential must not enter diagnostics")

    supervisor.begin_reserved_reload(operation.id, denied)
    assert (await asyncio.wait_for(supervisor.wait(operation), 5)).status == "rejected"
    assert supervisor.active is old and not old.stopping
    assert "private credential" not in str(supervisor.journal.get(operation.id).public_data())
    pending = supervisor.reserve_reload(uuid4().hex, supervisor.generation, supervisor.process_id, "owner")
    assert (await supervisor.stop()).safe
    assert pending.status == "cancelled"
    journal = RuntimeOperationJournal(tmp_path)
    try:
        assert journal.get(pending.id).status == "cancelled"
    finally:
        journal.close()


@pytest.mark.parametrize("failing_write", [1, 3, 5])
@pytest.mark.asyncio
async def test_journal_failure_never_claims_durable_success_or_bypasses_retirement(tmp_path, monkeypatch, failing_write):
    supervisor = supervisor_fixture(tmp_path, durable=True)
    old = await supervisor.start()
    original = supervisor.journal.store
    writes = 0

    def store(record):
        nonlocal writes
        writes += 1
        if writes == failing_write:
            raise OSError("private filesystem diagnostic")
        original(record)

    monkeypatch.setattr(supervisor.journal, "store", store)
    if failing_write == 1:
        with pytest.raises(RuntimeError, match="journal"):
            supervisor.reserve_reload(uuid4().hex, supervisor.generation, supervisor.process_id, "owner")
        assert not old.stopping and supervisor.state == "running"
    else:
        operation = supervisor.reserve_reload(uuid4().hex, supervisor.generation, supervisor.process_id, "owner")
        supervisor.begin_reserved_reload(operation.id, authorized)
        assert (await asyncio.wait_for(supervisor.wait(operation), 5)).status == "unknown"
        assert supervisor.journal.get(operation.id).status == "running"
        assert old.stopping is (failing_write == 5)
    assert supervisor.journal_error
    assert (await supervisor.stop()).safe


@pytest.mark.asyncio
async def test_journal_bounds_history_without_evicting_inflight_and_recovers_unknown_without_replay(tmp_path):
    supervisor = supervisor_fixture(tmp_path, durable=True)
    await supervisor.start()
    operation = supervisor.reserve_reload(uuid4().hex, supervisor.generation, supervisor.process_id, "owner")
    for _ in range(70):
        supervisor.request_reload(expected_runtime=object())
    assert supervisor.journal.get(operation.id).status == "pending"
    assert (await supervisor.stop()).safe
    original = RuntimeOperationJournal(tmp_path)
    record = operation.record().model_copy(update={"operation_id": uuid4().hex, "status": "running"})
    original.store(record)
    original.close()
    reopened = RuntimeOperationJournal(tmp_path)
    try:
        recovered = reopened.get(record.operation_id)
        assert recovered.status == "unknown" and recovered.stage == "complete"
        assert "will not be replayed" in recovered.diagnostics[-1]
        assert reopened.get(operation.id).status == "cancelled"
        if os.name != "nt":
            assert reopened.path.stat().st_mode & 0o777 == 0o600
    finally:
        reopened.close()


def test_journal_rejects_symbolic_link_and_releases_ownership(tmp_path):
    directory = tmp_path / ".storage"
    directory.mkdir()
    target = tmp_path / "target"
    target.write_text("unchanged", encoding="utf-8")
    (directory / "runtime-operations.db").symlink_to(target)
    with pytest.raises(ValueError, match="regular private file"):
        RuntimeOperationJournal(tmp_path)
    assert target.read_text(encoding="utf-8") == "unchanged"


def test_journal_marks_actual_process_interruption_unknown_without_replaying(tmp_path):
    code = """
import os, sys
from datetime import datetime, timezone
from pathlib import Path
from appdaemon.runtime_journal import ReloadRecord, RuntimeOperationJournal
journal = RuntimeOperationJournal(Path(sys.argv[1]))
journal.store(ReloadRecord(operation_id="a"*32, generation="b"*32, result_generation=None, process_id="c"*32,
    status="running", stage="retiring", diagnostics=[], created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc), owner_id="owner"))
os._exit(23)
"""
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 23, result.stderr
    journal = RuntimeOperationJournal(tmp_path)
    try:
        assert journal.get("a" * 32).status == "unknown"
        assert journal.get("a" * 32).process_id == "c" * 32
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_interrupted_status_reconciles_after_supervisor_reconstruction_with_owner_isolation(tmp_path):
    previous = supervisor_fixture(tmp_path, durable=True)
    await previous.start()
    operation = previous.reserve_reload(uuid4().hex, previous.generation, previous.process_id, "owner")
    assert (await previous.stop()).safe
    journal = RuntimeOperationJournal(tmp_path)
    journal.store(operation.record().model_copy(update={"status": "running", "stage": "retiring"}))
    journal.close()
    following = supervisor_fixture(tmp_path, durable=True)
    ad = await following.start()
    handler = SimpleNamespace(
        AD=ad,
        _runtime_reload_negotiated=True,
        auth_context=SimpleNamespace(user_id="owner", method="session"),
    )
    result = runtime_status(handler, {"operation_id": operation.id})
    assert result["operation"]["status"] == "unknown"
    assert result["operation"]["process_id"] == previous.process_id != result["process_id"]
    assert following._operation is None and following.state == "running"
    handler.auth_context.user_id = "another owner"
    hidden = runtime_status(handler, {"operation_id": operation.id})
    assert not hidden["available"] and hidden["outcome"] == "unknown" and "operation" not in hidden
    assert (await following.stop()).safe


def test_malformed_journal_object_fails_explicitly_without_retaining_process_lock(tmp_path):
    journal = RuntimeOperationJournal(tmp_path)
    path = journal.path
    journal.close()
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO operations VALUES(?,?,?,?)", ("a" * 32, "owner", "now", "[]"))
    with pytest.raises(ValueError, match="must be objects"):
        RuntimeOperationJournal(tmp_path)
    from appdaemon.storage import DatabaseOwnership

    ownership = DatabaseOwnership(path)
    ownership.acquire()
    ownership.release()


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_shared_reload(tmp_path):
    supervisor = supervisor_fixture(tmp_path)
    old = await supervisor.start()
    entered, release = asyncio.Event(), asyncio.Event()
    original = old.stop

    async def stop():
        entered.set()
        await release.wait()
        return await original()

    old.stop = stop
    operation = supervisor.request_reload(expected_runtime=old)
    assert supervisor.request_reload(expected_runtime=old) is operation
    waiter = asyncio.create_task(supervisor.wait(operation))
    await entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert operation.status == "running"
    release.set()
    assert (await supervisor.wait(operation)).status == "succeeded"
    assert supervisor.active is not old
    assert await supervisor.start() is supervisor.active
    assert (await supervisor.stop()).safe


@pytest.mark.asyncio
async def test_late_transition_and_utility_completion_cannot_affect_replacement(tmp_path):
    supervisor = supervisor_fixture(tmp_path)
    old = await supervisor.start()
    following = []
    observed = []
    first = supervisor.request_reload()

    def completed(_):
        following.append(supervisor.request_reload())
        asyncio.get_running_loop().call_soon(lambda: observed.append(supervisor.state))

    first._completion.add_done_callback(completed)
    await supervisor.wait(first)
    await supervisor.wait(following[0])
    assert observed == ["reloading"]

    async def failed():
        raise RuntimeError("retired utility failure")

    task = asyncio.create_task(failed())
    with pytest.raises(RuntimeError):
        await task
    supervisor._utility_finished(old, task)
    assert supervisor.state == "running" and supervisor._stop_task is None
    supervisor._utility_finished(supervisor.active, task)
    assert supervisor.utility_failure is task.exception()
    assert (await supervisor.stop()).safe
    assert supervisor.request_stop() is supervisor.request_stop()
    assert supervisor.state == "stopped"
    assert supervisor.request_reload().status == "conflict"


@pytest.mark.asyncio
async def test_tracking_is_bounded_and_preflight_diagnostics_are_sanitized(tmp_path):
    supervisor = supervisor_fixture(tmp_path)
    old = await supervisor.start()

    def invalid():
        raise ValueError("fixture credential must not enter operation diagnostics")

    supervisor.prepare = invalid
    result = await supervisor.wait(supervisor.request_reload())
    assert result.status == "rejected"
    assert result.diagnostics == ("configuration preflight failed (ValueError)",)
    assert supervisor.active is old and not old.stopping
    for _ in range(70):
        assert supervisor.request_reload(expected_runtime=object()).status == "stale"
    assert len(supervisor.operations) == 64
    assert (await supervisor.stop()).safe


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["logs", "module_debug"])
async def test_reload_rejects_changed_process_logging_without_retiring_runtime(tmp_path, setting):
    supervisor = supervisor_fixture(tmp_path)
    old = await supervisor.start()
    candidate = supervisor.initial.model.model_copy(deep=True)
    if setting == "logs":
        candidate.logs.root["main_log"] = AppDaemonLogConfig(level="WARNING")
    else:
        candidate.appdaemon.module_debug.root = {"synthetic": "DEBUG"}
    supervisor.prepare = lambda: PreparedConfiguration(candidate, {})

    result = await supervisor.wait(supervisor.request_reload())

    assert result.status == "rejected"
    assert supervisor.active is old and not old.stopping
    assert (await supervisor.stop()).safe


@pytest.mark.asyncio
async def test_conventional_degraded_startup_is_not_a_known_good_recovery_candidate(tmp_path):
    supervisor = supervisor_fixture(tmp_path)
    original = supervisor.initialize

    async def degraded(model):
        ad = await original(model)
        ad.plugins.config = {"missing": SimpleNamespace(disabled=False)}
        ad.plugins.plugin_objs = {}
        return ad

    supervisor.initialize = degraded
    assert await supervisor.start() is supervisor.active
    assert supervisor._known_good is None
    result = await supervisor.wait(supervisor.request_reload())
    assert result.status == "initialization_failed"
    assert "no ready configuration" in result.diagnostics[-1]
    assert (await supervisor.stop()).safe
