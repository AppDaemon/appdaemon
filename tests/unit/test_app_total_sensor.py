"""Tests for the configured-app total sensor."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.app_management import AppManagement
from appdaemon.models.config.app import AllAppConfig
from appdaemon.models.internal.app_management import UpdateActions

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


def make_management(config):
    management = object.__new__(AppManagement)
    management.AD = MagicMock()
    management.AD.app_dir = Path("/apps")
    management.AD.plugins.any_plugin_inactive.return_value = True
    management.logger = MagicMock()
    management.objects = {}
    management.dependency_manager = MagicMock()
    management.dependency_manager.app_deps.app_config = config
    management.dependency_manager.app_deps.rev_graph = {}
    management.dependency_manager.app_deps.dep_graph = {}
    management.dependency_manager.app_deps.candidate_config_files = set()
    management.dependency_manager.app_deps.selected_config_files = set()
    management.dependency_manager.app_config_files = set()
    files = management.dependency_manager.app_deps.files

    def update_candidate(_paths):
        candidate = set(management.dependency_manager.app_config_files) - files.deleted
        candidate |= files.new | files.modified
        management.dependency_manager.app_deps.candidate_config_files = candidate

    management.dependency_manager.app_deps.update.side_effect = update_candidate
    management.dependency_manager.app_deps.commit_candidate.side_effect = lambda _config: setattr(
        management.dependency_manager, "app_config_files", set(management.dependency_manager.app_deps.candidate_config_files)
    )
    management.add_entity = AsyncMock()
    management.set_state = AsyncMock()
    management.cancelled_app_start_seeds = set()
    management.manually_stopped_apps = set()
    management.dependency_stopped_by = {}
    management.stale_namespace_apps = set()
    management.deferred_app_starts = set()
    management.last_app_namespaces = {}
    management.stopped_plugin_apps = {}
    return management


async def test_total_initially_counts_apps_not_global_modules():
    config = AllAppConfig.model_validate({
        "running": {"module": "mod", "class": "App"},
        "disabled": {"module": "mod", "class": "App", "disable": True},
        "shared": {"module": "shared", "global": True},
    })
    management = make_management(config)

    await management.init_admin_stats()

    management.add_entity.assert_any_await("sensor.total_apps", 2, {"friendly_name": "Total Apps"})


async def test_total_tracks_in_memory_creation_even_if_start_fails():
    management = make_management(AllAppConfig())
    management.create_app_object = AsyncMock(side_effect=RuntimeError("cannot instantiate"))

    with pytest.raises(RuntimeError, match="cannot instantiate"):
        await management.create_app("new", module="mod", **{"class": "App", "write_app_file": False})

    management.set_state.assert_awaited_once_with("sensor.total_apps", state=1)


async def test_total_tracks_config_file_addition_and_deletion():
    config = AllAppConfig()
    management = make_management(config)
    files = management.config_filecheck
    files.there_were_changes = True
    files.new = {Path("/apps/example.yaml")}
    files.modified = set()
    files.deleted = set()
    management.get_app_config_files_async = AsyncMock(return_value=[])
    added = AllAppConfig.model_validate({"example": {"module": "mod", "class": "App"}})
    added.root["example"].config_path = Path("/apps/example.yaml")
    management.read_all = AsyncMock(side_effect=[added, AllAppConfig()])

    await management.check_app_config_files(UpdateActions())
    management.set_state.assert_awaited_with("sensor.total_apps", state=1)

    files.new = set()
    files.deleted = {Path("/apps/example.yaml")}
    await management.check_app_config_files(UpdateActions())
    management.set_state.assert_awaited_with("sensor.total_apps", state=0)
