import pytest

from .test_runtime_reload_poc import experiment

pytestmark = [pytest.mark.functional, pytest.mark.ci]


def test_hass_services_dispatch_through_replacement_runtimes_and_plugin(tmp_path):
    result = experiment(tmp_path, "supervisor-api-hass-cycles", timeout=65)
    assert result["operations"] == ["succeeded"] * 3
    assert len({row["runtime_generation"] for row in result["cycles"]}) == 4
    assert {row["pid"] for row in result["cycles"]} == {result["pid"]}
    assert len({row["active"]["fds"] for row in result["cycles"]}) == 1
    assert result["persistent_extension_counter"] == 4
    assert result["hass_plugin_restart"]["status"] == "succeeded"
    assert result["hass_connections"] == 5
    for row in result["cycles"]:
        for name in ("root", "child"):
            calls = [call for call in result["hass_service_calls"] if call["runtime_generation"] == row["runtime_generation"] and call["app"] == name]
            assert {"initialize", "timer", "callback"} <= {call["phase"] for call in calls}
            assert all(call["plugin_generation"] == row["plugin_generation"] for call in row["hass_service_results"] if call["app"] == name)
    assert sum(call["phase"] == "after_retired_cleanup" for call in result["hass_service_calls"]) == 3
    assert len({call["plugin_generation"] for call in result["hass_service_calls"]}) == 5
    assert [item for item in result["trace"] if item.startswith("app:init")] == ["app:init:root", "app:init:child"] * 5
    assert [item for item in result["trace"] if item.startswith("app:term")] == ["app:term:child", "app:term:root"] * 5
    assert all(not any(row["retired"].values()) for row in result["cycles"][:3])


def test_real_management_api_reloads_and_reconciles_without_replay(tmp_path):
    result = experiment(tmp_path, "supervisor-api-cycles", timeout=65)
    assert result["operations"] == ["succeeded"] * 3
    assert len({row["runtime_id"] for row in result["cycles"]}) == 4
    assert len({row["runtime_generation"] for row in result["cycles"]}) == 4
    assert len({row["process_id"] for row in result["cycles"]}) == 1
    assert {row["pid"] for row in result["cycles"]} == {result["pid"]}
    assert len({row["active"]["fds"] for row in result["cycles"]}) == 1
    assert all(row["ack_received"] and row["duplicate_did_not_replay"] for row in result["cycles"][:3])
    assert all(row["reconciled"]["operation"]["status"] == "succeeded" for row in result["cycles"][:3])
    assert all(not any(row["retired"].values()) for row in result["cycles"][:3])
    assert result["trace"].count("extension:start") == result["trace"].count("extension:stop") == 4
    assert result["trace"].count("plugin:start") == result["trace"].count("plugin:stop") == 4
    assert [item for item in result["trace"] if item.startswith("app:init")] == ["app:init:root", "app:init:child"] * 4
    assert [item for item in result["trace"] if item.startswith("app:term")] == ["app:term:child", "app:term:root"] * 4
    assert result["persistent_extension_counter"] == 4 and result["stale_app_rejections"] == 3


def test_real_management_api_authorization_and_revoked_session(tmp_path):
    result = experiment(tmp_path, "supervisor-api-security")
    assert result["security"] == {
        "unauthenticated_rejections": 2,
        "nonadministrator_rejections": 2,
        "revoked_session_close_code": 1008,
        "revoked_accepted_operation": "rejected",
        "expired_session_close_code": 1008,
        "other_administrator_record_isolated": True,
    }


def test_real_management_api_serializes_concurrent_and_duplicate_requests(tmp_path):
    result = experiment(tmp_path, "supervisor-api-concurrent")
    assert result["operations"] == ["succeeded"]
    assert result["cycles"][0]["duplicate_did_not_replay"]
    assert result["trace"].count("extension:start") == 2


@pytest.mark.parametrize("mode", ["ack-loss", "ack-timeout"])
def test_real_management_api_reconciles_lost_acknowledgement_without_replay(tmp_path, mode):
    result = experiment(tmp_path, "supervisor-api-" + mode)
    assert result["operations"] == ["succeeded"] and result["lost_ack_reconciled"]
    assert result["trace"].count("extension:start") == 2


@pytest.mark.parametrize(
    "mode,status",
    [
        ("invalid", "rejected"),
        ("recovery", "recovered"),
        ("unrecoverable", "initialization_failed"),
        ("unsafe-worker", "unsafe_shutdown"),
        ("unsafe-storage", "unsafe_shutdown"),
        ("unsafe-extension", "unsafe_shutdown"),
        ("cleanup-unsafe", "cleanup_unsafe"),
    ],
)
def test_real_management_api_failure_outcomes_are_durable_and_honest(tmp_path, mode, status):
    result = experiment(tmp_path, "supervisor-api-" + mode)
    assert result["operations"] == [status]
    row = result["cycles"][0]
    record = row["reconciled"]["operation"] if "reconciled" in row else row["durable_terminal_record"]
    assert record["status"] == status and row["ack_received"]
    if status == "rejected":
        assert row["original_remained_operational"]
    if status in {"unsafe_shutdown", "cleanup_unsafe"}:
        assert result["final_supervisor_state"] == "unsafe"


def test_normal_entrypoint_supervisor_reloads_four_runtimes(tmp_path):
    result = experiment(tmp_path, "supervisor-cycles", timeout=65)
    assert result["outcome"] == "supervisor_pass"
    assert result["operations"] == ["succeeded"] * 3
    assert len({row["runtime_id"] for row in result["cycles"]}) == 4
    assert len({row["generation"] for row in result["cycles"]}) == 4
    assert len({row["plugin_generation"] for row in result["cycles"]}) == 4
    assert {row["pid"] for row in result["cycles"]} == {result["pid"]}
    assert result["persistent_extension_counter"] == 4
    assert result["stale_app_rejections"] == 3
    assert result["trace"].count("extension:start") == result["trace"].count("extension:stop") == 4
    assert [item for item in result["trace"] if item.startswith("app:init")] == ["app:init:root", "app:init:child"] * 4
    assert [item for item in result["trace"] if item.startswith("app:term")] == ["app:term:child", "app:term:root"] * 4
    assert all(row["websocket_close_code"] == 1001 for row in result["cycles"][:3])
    assert result["process_sentinel_survived"]
    assert len({row["active"]["fds"] for row in result["cycles"]}) == 1


def test_inherited_secrets_survive_cold_start_and_changed_configuration_reloads(tmp_path):
    result = experiment(tmp_path, "supervisor-api-secret-cycles", timeout=65)
    assert result["operations"] == ["succeeded"] * 3
    assert all(row["secret_generation_verified"] for row in result["cycles"])
    assert len({row["runtime_generation"] for row in result["cycles"]}) == 4
    assert {row["pid"] for row in result["cycles"]} == {result["pid"]}
    assert all(not any(row["retired"].values()) for row in result["cycles"][:3])
    assert all(row["retired_secret_context_isolated"] for row in result["cycles"][:3])
    assert result["cycles"][1]["validated_secret_snapshot_preserved"]
    assert result["trace"].count("app:init:root") == result["trace"].count("app:init:child") == 4
    assert result["persistent_extension_counter"] == 4
    assert "synthetic-generation-" not in repr(result)
    assert "synthetic-unvalidated-secret" not in repr(result)


def test_invalid_saved_configuration_keeps_original_runtime_operational(tmp_path):
    result = experiment(tmp_path, "supervisor-invalid")
    assert result["operations"] == ["rejected"]
    assert result["cycles"][0]["original_remained_operational"]


@pytest.mark.parametrize("baseline,expected", [(True, 2), (False, 1)])
def test_same_generation_termination_compared_with_unchanged_base(tmp_path, baseline, expected):
    mode = "supervisor-termination-baseline" if baseline else "supervisor-termination"
    result = experiment(tmp_path, mode)
    assert result["trace"].count("app:init:child") == 1
    assert result["trace"].count("app:term:child") == expected
    assert [row for row in result["termination_generations"] if row.startswith("child:")] == ["child:" + result["retained_child_generation"]] * expected


@pytest.mark.parametrize("resource", ["worker", "storage", "extension"])
def test_unsafe_retirement_prohibits_replacement(tmp_path, resource):
    result = experiment(tmp_path, f"supervisor-unsafe-{resource}")
    assert result["operations"] == ["unsafe_shutdown"]
    assert len(result["cycles"]) == 1
    assert result["cycles"][0]["after_stop"]["database_ownership"]


@pytest.mark.parametrize(
    "mode,status,attempts",
    [
        ("supervisor-recovery", "recovered", 2),
        ("supervisor-unrecoverable", "initialization_failed", 2),
        ("supervisor-cleanup-unsafe", "cleanup_unsafe", 1),
        ("supervisor-stop-recovery", "cancelled", 2),
    ],
)
def test_bounded_replacement_recovery_and_cleanup(tmp_path, mode, status, attempts):
    result = experiment(tmp_path, mode)
    assert result["operations"] == [status]
    assert result["replacement_constructions"] == attempts


def test_signal_termination_interrupts_initialization(tmp_path):
    result = experiment(tmp_path, "supervisor-stop-initialization")
    assert result["outcome"] == "interrupted_initialization"
    assert not result["runtime_started"]


def test_signal_termination_takes_precedence_over_reload(tmp_path):
    result = experiment(tmp_path, "supervisor-stop-reload")
    assert result["operations"] == ["cancelled"]


def test_initialization_uses_preflight_snapshot_after_saved_sources_change(tmp_path):
    result = experiment(tmp_path, "supervisor-snapshot")
    assert result["operations"] == ["succeeded"]
    assert result["diagnostics"] == ["saved sources changed after preflight; using the validated snapshot"]


def test_conventional_loop_exit_retires_runtime_outside_running_loop(tmp_path):
    result = experiment(tmp_path, "supervisor-stop-loop")
    assert result["outcome"] == "external_loop_stop"
    assert result["final_supervisor_state"] == "stopped"
