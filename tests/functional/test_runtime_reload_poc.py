"""Bounded subprocess experiments keep lifecycle defects out of pytest's process."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from appdaemon.version import __version__

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tests/functional/reproducers/runtime_reload.py"
pytestmark = [pytest.mark.functional, pytest.mark.ci]


def experiment(tmp_path, mode, timeout=40):
    output = tmp_path / "result.json"
    command = [sys.executable, str(SCRIPT), mode, str(tmp_path / "config"), str(output)]
    process = subprocess.run(
        command,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        timeout=timeout,
        capture_output=True,
        text=True,
        check=False,
    )
    unsafe = mode in {"open-storage", "busy-worker", "busy-extension", "ownership-failure", "supervisor-cleanup-unsafe", "supervisor-api-cleanup-unsafe"}
    if unsafe or mode.startswith(("supervisor-unsafe", "supervisor-api-unsafe")):
        assert process.returncode != 0
        assert "replacement is prohibited" in process.stderr
    else:
        assert process.returncode == 0, process.stdout + process.stderr
    if mode == "supervisor-api-hass-cycles":
        assert "Attempt to call Home Assistant while disconnected" not in process.stdout + process.stderr
    if mode == "supervisor-api-cycles":
        messages = [
            line.split(" INFO AppDaemon: ", 1)[1]
            for line in process.stdout.splitlines()
            if " INFO AppDaemon: " in line
        ]
        assert messages[:3] == ["-" * 60, f"AppDaemon v{__version__} Starting", "-" * 60]
        assert messages.count(f"AppDaemon v{__version__} Starting") == 4
        assert messages.count("Python version is %s.%s.%s" % sys.version_info[:3]) == 4
        assert messages.count("AppDaemon is stopped") == 4
    if mode in {"supervisor-api-unsafe-worker", "supervisor-api-unsafe-storage"}:
        assert "AppDaemon is stopped" not in process.stdout + process.stderr
    if mode == "supervisor-api-secret-cycles":
        assert "synthetic-generation-" not in process.stdout + process.stderr
        assert "synthetic-unvalidated-secret" not in process.stdout + process.stderr
    return json.loads(output.read_text())


def test_main_context_retires_without_waiting_for_process_tasks(tmp_path):
    result = experiment(tmp_path, "baseline")
    assert result["outcome"] == "safe_shutdown"
    assert len(result["cycles"]) == 1
    cycle = result["cycles"][0]
    assert cycle["after_stop"]["handlers"] == 0
    assert cycle["retained_runtime_callbacks"] == 0
    assert cycle["new_import_paths"] == 0
    assert cycle["stop_seconds"] < 1
    assert result["process_sentinel_survived"]


def test_four_controlled_runtime_cycles_preserve_pid_resources_and_data(tmp_path):
    result = experiment(tmp_path, "controlled", timeout=60)
    assert result["outcome"] == "controlled_feasibility_pass"
    cycles = result["cycles"]
    assert len(cycles) == 4
    assert result["process_callbacks_after_teardown"] == 0
    assert len({cycle["runtime_id"] for cycle in cycles}) == 4
    assert len({cycle["generation"] for cycle in cycles}) == 4
    assert len({cycle["plugin_generation"] for cycle in cycles}) == 4
    assert {cycle["pid"] for cycle in cycles} == {result["pid"]}
    assert result["persistent_extension_counter"] == 4
    assert result["stale_app_rejections"] == 3
    assert result["trace"].count("plugin:start") == 4
    assert result["trace"].count("plugin:stop") == 4
    assert result["trace"].count("extension:start") == 4
    assert result["trace"].count("extension:stop") == 4
    starts = [line for line in result["trace"] if line.startswith("app:init")]
    terms = [line for line in result["trace"] if line.startswith("app:term")]
    assert starts == ["app:init:root", "app:init:child"] * 4
    assert terms == ["app:term:child", "app:term:root"] * 4
    for key in ("handlers", "fds", "app_callbacks"):
        assert len({cycle["active"][key] for cycle in cycles}) == 1


def test_open_transaction_prevents_safe_runtime_retirement(tmp_path):
    result = experiment(tmp_path, "open-storage")
    assert result["outcome"] == "unsafe_shutdown"
    assert result["new_storage_session_rejected"]
    assert result["cycles"][0]["shutdown_status"] == "unsafe"
    assert result["cycles"][0]["after_stop"]["database_ownership"]
    assert result["cycles"][0]["after_stop"]["storage_engine"]
    assert result["cycles"][0]["after_stop"]["threads"]


def test_invalid_saved_configuration_is_rejected_before_shutdown(tmp_path):
    result = experiment(tmp_path, "invalid-config")
    assert result["preflight"] == "rejected_before_shutdown"
    assert result["outcome"] == "preflight_rejected"
    assert len(result["cycles"]) == 1


def test_closed_extension_context_rejects_managed_work(tmp_path):
    result = experiment(tmp_path, "closed-extension")
    assert result["outcome"] == "safe_shutdown"
    assert result["closed_context_rejected_task"]
    assert not result["cycles"][0]["barrier"]["tasks"]


def test_uncooperative_executor_returns_responsive_unsafe_outcome(tmp_path):
    result = experiment(tmp_path, "busy-worker", timeout=14)
    assert result["outcome"] == "unsafe_shutdown"
    assert result["cycles"][0]["shutdown_status"] == "unsafe"
    assert result["cycles"][0]["stop_seconds"] < 10
    assert any(item.startswith("executor threads:") for item in result["cycles"][0]["outstanding"])
    assert result["process_sentinel_survived"]
    assert len(result["cycles"]) == 1
    assert result["persistent_namespace_retained"]


def test_uncooperative_extension_task_blocks_replacement_without_hanging(tmp_path):
    result = experiment(tmp_path, "busy-extension", timeout=20)
    cycle = result["cycles"][0]
    assert cycle["shutdown_status"] == "unsafe"
    assert cycle["stop_seconds"] < 15
    assert any(item.startswith("runtime tasks:") for item in cycle["outstanding"])
    assert cycle["after_stop"]["extension_instances"] == 1
    assert cycle["after_stop"]["database_ownership"]
    assert result["process_sentinel_survived"]
    assert len(result["cycles"]) == 1
    assert result["persistent_namespace_retained"]


def test_failed_ownership_release_retains_the_replacement_guard(tmp_path):
    result = experiment(tmp_path, "ownership-failure")
    cycle = result["cycles"][0]
    assert cycle["shutdown_status"] == "unsafe"
    assert cycle["after_stop"]["database_ownership"]
    assert result["retained_logging_guard"]
    assert "retirement: RuntimeError" in cycle["failures"]
    assert result["process_sentinel_survived"]


def test_connected_managed_websocket_retires_with_the_runtime(tmp_path):
    result = experiment(tmp_path, "open-websocket")
    assert result["authenticated_websocket_open"]
    assert result["websocket_close_code"] == 1001
    assert len(result["cycles"]) == 1
    cycle = result["cycles"][0]
    assert cycle["stop_seconds"] < 5
    assert not cycle["after_stop"]["listener"]
    assert not cycle["after_stop"]["tasks"]
    assert not cycle["after_stop"]["threads"]


def test_runtime_shutdown_rejects_internal_lifecycle_starts(tmp_path):
    result = experiment(tmp_path, "late-lifecycle")
    assert result["outcome"] == "safe_shutdown"
    assert "extension:rejected_start_during_shutdown" in result["trace"]
    assert "extension:admitted_start_during_shutdown" not in result["trace"]
    assert result["trace"].count("app:init:child") == 1
    assert result["trace"].count("app:term:child") == 1


@pytest.mark.parametrize("mode", ["partial-construction", "partial-initialization"])
def test_partial_startup_has_an_explicit_retirement_outcome(tmp_path, mode):
    result = experiment(tmp_path, mode)
    assert result["process_sentinel_survived"]
    assert not result["pending_runtime_tasks"]
    assert not result["runtime_threads"]
    if mode == "partial-construction":
        assert result["shutdown_status"] == "unsafe"
        assert "construction: StorageError" in result["failures"]
    else:
        assert result["shutdown_status"] == "safe"
        assert not result["database_ownership"]
        assert not result["retained_handlers"]
