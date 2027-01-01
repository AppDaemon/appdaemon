import os
from argparse import Namespace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon import __main__ as appdaemon_main
from appdaemon.app_management import AppManagement
from appdaemon.dependency_manager import AppDeps, DependencyManager
from appdaemon.exceptions import ConfigReadFailure, ConfigurationConflict
from appdaemon.models.config.app import AllAppConfig, AppConfig, GlobalModules
from appdaemon.models.config.sequence import SequenceConfig
from appdaemon.models.config.yaml import MainConfig
from appdaemon.models.internal.app_management import UpdateActions
from appdaemon.utils.file import read_config_file, write_config_file
from appdaemon.utils.file.discovery import resolve_app_config_files
from appdaemon.utils.file.yaml import yaml_secret_context

pytestmark = [pytest.mark.ci, pytest.mark.unit]


APP_YAML = """\
lamp:
  module: lamp
  class: Lamp
"""

APP_TOML = """\
[lamp]
module = "lamp"
class = "Lamp"
"""


def config_paths(directory: Path) -> set[Path]:
    return {path for path in directory.iterdir() if path.suffix in {".yaml", ".yml", ".toml"}}


def make_live_management(app_dir: Path) -> AppManagement:
    management = object.__new__(AppManagement)
    management.AD = MagicMock()
    management.AD.app_dir = app_dir
    management.AD.config._yaml_secret_context = None
    management.AD.plugins.any_plugin_inactive.return_value = True
    management.AD.sequences.normalized.side_effect = lambda name: f"sequence.{name}"
    management.logger = MagicMock()
    management.error = MagicMock()
    management.objects = {}
    management.dependency_manager = DependencyManager.from_app_directory(app_dir)
    management.dependency_manager.app_deps.files.update(config_paths(app_dir))
    management.add_entity = AsyncMock()
    management.set_state = AsyncMock()
    management.cancelled_app_start_seeds = set()
    management.dependency_stopped_by = {}
    management.last_app_namespaces = {}
    management.stale_namespace_apps = set()
    management.deferred_app_starts = set()
    management.manually_stopped_apps = set()
    management.stopped_plugin_apps = {}

    async def get_app_config_files() -> set[Path]:
        return config_paths(app_dir)

    async def read_one_config_file(path: Path) -> AllAppConfig:
        with yaml_secret_context(management.AD.config._yaml_secret_context):
            return AllAppConfig.model_validate(read_config_file(path, app_config=True))

    management.get_app_config_files_async = get_app_config_files
    management.read_config_file = AsyncMock(side_effect=read_one_config_file)
    return management


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["startup", "live"])
async def test_dependency_scans_inherit_runtime_main_secrets(tmp_path: Path, phase: str):
    main = tmp_path / "appdaemon.yaml"
    main.write_text("appdaemon: {latitude: 0, longitude: 0, elevation: 0, time_zone: UTC}\n")
    (tmp_path / "secrets.yaml").write_text("credential: synthetic-main-secret\n")
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    app_file = app_dir / "lamp.yaml"
    app_file.write_text(APP_YAML)
    management = make_live_management(app_dir)
    management.runtime_dependencies = MagicMock()
    management.AD.config = MainConfig.from_config_file(main).appdaemon
    management.get_python_files_async = AsyncMock(return_value=[])
    app_file.write_text(APP_YAML + "  credential: !secret credential\n")

    if phase == "startup":
        await management._init_dep_manager()
        assert management.app_config.root["lamp"].args["credential"] == "synthetic-main-secret"

    # Include an unchanged repeat scan, which previously retried the same failure.
    for _ in range(2):
        await management.check_app_config_files(UpdateActions())
        assert management.app_config.root["lamp"].args["credential"] == "synthetic-main-secret"
        assert management.dependency_manager.app_deps.candidate_app_config.root["lamp"].args["credential"] == "synthetic-main-secret"
    management.logger.error.assert_not_called()
    with pytest.raises(ConfigReadFailure):
        read_config_file(app_file, app_config=True)


def test_app_source_selection_prefers_yaml_and_tracks_shadowed_toml(tmp_path: Path):
    yaml_file = tmp_path / "lamp.yaml"
    toml_file = tmp_path / "lamp.toml"
    yaml_file.write_text(APP_YAML)
    toml_file.write_text(APP_TOML)

    selection = resolve_app_config_files(config_paths(tmp_path))

    assert selection.selected == (yaml_file.resolve(),)
    assert selection.shadowed == ((toml_file.resolve(), yaml_file.resolve()),)
    assert set(selection.candidates) == {yaml_file.resolve(), toml_file.resolve()}


def test_yml_is_a_supported_app_config_suffix(tmp_path: Path):
    config_file = tmp_path / "lamp.yml"
    config_file.write_text(APP_YAML)

    deps = AppDeps.from_paths({config_file})
    lamp = deps.app_config.root["lamp"]

    assert isinstance(lamp, AppConfig)
    assert lamp.module_name == "lamp"
    assert deps.selected_config_files == {config_file.resolve()}


def test_yml_app_config_can_be_written_by_core_helper(tmp_path: Path):
    config_file = tmp_path / "lamp.yml"

    write_config_file(config_file, lamp={"module": "lamp", "class": "Lamp"})

    loaded = read_config_file(config_file, app_config=True)
    assert loaded is not None
    assert loaded["lamp"]["class"] == "Lamp"


def test_directory_discovery_excludes_application_secrets_files(tmp_path: Path):
    app_dir = tmp_path / "apps"
    app_dir.mkdir()
    app_file = app_dir / "lamp.yaml"
    app_file.write_text("lamp: {module: lamp, class: Lamp, credential: !secret credential}\n")
    (app_dir / "secrets.yaml").write_text("credential: synthetic-local-secret\n")

    manager = DependencyManager.from_app_directory(app_dir)

    assert manager.app_config_files == {app_file.resolve()}
    assert set(manager.app_deps.app_config.root) == {"lamp"}


def test_yaml_and_yml_with_same_stem_are_rejected(tmp_path: Path):
    yaml_file = tmp_path / "lamp.yaml"
    yml_file = tmp_path / "lamp.yml"
    yaml_file.write_text(APP_YAML)
    yml_file.write_text(APP_YAML)

    with pytest.raises(ConfigurationConflict, match="Conflicting YAML app configuration files"):
        resolve_app_config_files({yaml_file, yml_file})


def test_duplicate_app_definitions_report_both_sources(tmp_path: Path):
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.toml"
    first.write_text(APP_YAML)
    second.write_text(APP_TOML)

    with pytest.raises(ConfigurationConflict) as caught:
        AppDeps.from_paths({first, second})

    assert str(first.resolve()) in str(caught.value)
    assert str(second.resolve()) in str(caught.value)


def test_live_duplicate_conflict_keeps_previous_active_app_config(tmp_path: Path):
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.write_text(APP_YAML)
    second.write_text("""\
sensor:
  module: sensor
  class: Sensor
""")
    deps = AppDeps.from_paths({first, second})
    previous_config = deps.app_config
    second.write_text(APP_YAML)
    stat = second.stat()
    os.utime(second, (stat.st_atime, stat.st_mtime + 10))

    with pytest.raises(ConfigurationConflict):
        deps.update({first, second})

    assert deps.app_config is previous_config
    assert "sensor" in deps.app_config.root


def test_live_parse_failure_keeps_previous_active_app_config(tmp_path: Path):
    config_file = tmp_path / "lamp.yaml"
    config_file.write_text(APP_YAML)
    deps = AppDeps.from_paths({config_file})
    previous_config = deps.app_config
    previous_graph = deps.dep_graph
    config_file.write_text("lamp: [synthetic-invalid-configuration\n")
    stat = config_file.stat()
    os.utime(config_file, (stat.st_atime, stat.st_mtime + 10))

    with pytest.raises(ConfigReadFailure):
        deps.update({config_file})

    assert deps.app_config is previous_config
    assert deps.dep_graph is previous_graph


def test_valid_live_config_remains_a_candidate_until_committed(tmp_path: Path):
    config_file = tmp_path / "lamp.yaml"
    config_file.write_text(APP_YAML)
    deps = AppDeps.from_paths({config_file})
    previous_config = deps.app_config
    config_file.write_text(APP_YAML.replace("Lamp", "NewLamp"))
    stat = config_file.stat()
    os.utime(config_file, (stat.st_atime, stat.st_mtime + 10))

    deps.update({config_file})

    assert deps.app_config is previous_config
    candidate_lamp = deps.candidate_app_config.root["lamp"]
    assert isinstance(candidate_lamp, AppConfig)
    assert candidate_lamp.class_name == "NewLamp"
    assert deps.selected_config_files == {config_file.resolve()}

    deps.commit_candidate(deps.candidate_app_config)

    active_lamp = deps.app_config.root["lamp"]
    assert isinstance(active_lamp, AppConfig)
    assert active_lamp.class_name == "NewLamp"


def test_shadowed_toml_is_ignored_until_yaml_is_removed(tmp_path: Path):
    yaml_file = tmp_path / "lamp.yaml"
    toml_file = tmp_path / "lamp.toml"
    yaml_file.write_text(APP_YAML)
    toml_file.write_text(APP_TOML)
    deps = AppDeps.from_paths({yaml_file, toml_file})
    active_config = deps.app_config

    toml_file.write_text(APP_TOML.replace("Lamp", "IgnoredLamp"))
    stat = toml_file.stat()
    os.utime(toml_file, (stat.st_atime, stat.st_mtime + 10))
    deps.update({yaml_file, toml_file})

    candidate_lamp = deps.candidate_app_config.root["lamp"]
    assert isinstance(candidate_lamp, AppConfig)
    assert candidate_lamp.class_name == "Lamp"
    assert deps.app_config is active_config

    yaml_file.unlink()
    deps.update({toml_file})

    assert deps.candidate_config_files == {toml_file.resolve()}
    candidate_lamp = deps.candidate_app_config.root["lamp"]
    assert isinstance(candidate_lamp, AppConfig)
    assert candidate_lamp.class_name == "IgnoredLamp"


def test_global_modules_and_sequences_merge_deterministically(tmp_path: Path):
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.write_text(
        """\
global_modules: [first_module, shared_module]
sequence:
  first_sequence:
    steps: []
  shared_sequence:
    steps:
      - wait_state:
          entity_id: sensor.example
          state: "1"
"""
    )
    second.write_text(
        """\
global_modules: [second_module, shared_module]
sequence:
  second_sequence:
    steps: []
  shared_sequence:
    steps:
      - wait_state:
          entity_id: sensor.example
          state: "2"
"""
    )

    config = AllAppConfig.from_config_files({second, first})
    global_modules = config.root["global_modules"]
    sequences = config.root["sequence"]

    assert isinstance(global_modules, GlobalModules)
    assert isinstance(sequences, SequenceConfig)
    assert global_modules.root == {"first_module", "second_module", "shared_module"}
    assert set(sequences.root) == {"first_sequence", "second_sequence", "shared_sequence"}
    assert sequences.root["shared_sequence"].config_path == second.resolve()


@pytest.mark.asyncio
async def test_live_special_config_update_preserves_unchanged_sources(tmp_path: Path):
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.write_text(
        """\
global_modules: [first_module, shared_module]
sequence:
  first_sequence:
    steps: []
"""
    )
    second.write_text(
        """\
global_modules: [second_module, shared_module]
sequence:
  second_sequence:
    steps: []
"""
    )
    management = make_live_management(tmp_path)

    first.write_text(
        """\
global_modules: [updated_module, shared_module]
sequence:
  first_sequence:
    steps: []
    hot_reload: true
"""
    )
    stat = first.stat()
    os.utime(first, (stat.st_atime, stat.st_mtime + 10))
    update = UpdateActions()
    await management.check_app_config_files(update)

    modules = management.app_config.root["global_modules"]
    sequences = management.app_config.root["sequence"]
    assert isinstance(modules, GlobalModules)
    assert isinstance(sequences, SequenceConfig)
    assert modules.root == {"updated_module", "second_module", "shared_module"}
    assert set(sequences.root) == {"first_sequence", "second_sequence"}
    assert sequences.root["second_sequence"].config_path == second.resolve()
    assert update.sequences.reload == {"first_sequence"}
    assert management.dependency_manager.app_deps.selected_config_files == {first.resolve(), second.resolve()}

    first.unlink()
    update = UpdateActions()
    await management.check_app_config_files(update)

    modules = management.app_config.root["global_modules"]
    sequences = management.app_config.root["sequence"]
    assert isinstance(modules, GlobalModules)
    assert isinstance(sequences, SequenceConfig)
    assert modules.root == {"second_module", "shared_module"}
    assert set(sequences.root) == {"second_sequence"}
    assert update.sequences.term == {"first_sequence"}
    assert management.dependency_manager.app_deps.selected_config_files == {second.resolve()}

    second.unlink()
    update = UpdateActions()
    await management.check_app_config_files(update)
    assert "global_modules" not in management.app_config.root
    assert "sequence" not in management.app_config.root
    assert update.sequences.term == {"second_sequence"}

    third = tmp_path / "third.yaml"
    third.write_text(
        """\
global_modules: [third_module]
sequence:
  new_sequence:
    steps: []
"""
    )
    update = UpdateActions()
    await management.check_app_config_files(update)
    assert management.app_config.root["global_modules"].root == {"third_module"}
    assert set(management.app_config.root["sequence"].root) == {"new_sequence"}
    assert update.sequences.init == {"new_sequence"}


@pytest.mark.asyncio
async def test_rejected_live_duplicate_preserves_active_config_and_provenance(tmp_path: Path):
    first = tmp_path / "first.yaml"
    first.write_text(APP_YAML)
    management = make_live_management(tmp_path)
    app_deps = management.dependency_manager.app_deps
    active_config = app_deps.app_config
    active_graph = app_deps.dep_graph
    active_reverse_graph = app_deps.rev_graph
    active_sources = set(app_deps.selected_config_files)
    candidate_sources = set(app_deps.candidate_config_files)

    second = tmp_path / "second.yaml"
    second.write_text(APP_YAML)
    returned_graph = await management.check_app_config_files(UpdateActions())

    assert returned_graph == active_reverse_graph
    assert app_deps.app_config is active_config
    assert app_deps.candidate_app_config is active_config
    assert app_deps.dep_graph is active_graph
    assert app_deps.rev_graph is active_reverse_graph
    assert app_deps.selected_config_files == active_sources
    assert app_deps.candidate_config_files == candidate_sources
    assert active_config.root["lamp"].config_path == first.resolve()
    assert management.objects == {}


def test_main_config_yaml_precedes_toml_within_directory(tmp_path: Path):
    yaml_file = tmp_path / "appdaemon.yaml"
    toml_file = tmp_path / "appdaemon.toml"
    yaml_file.write_text("invalid: [")
    toml_file.write_text("[appdaemon]\ntime_zone = 'UTC'\n")

    args = Namespace(config=str(tmp_path), configfile=None)
    selected, _ = appdaemon_main.resolve_config_file(args)

    assert selected == yaml_file.resolve()
    with pytest.raises(ConfigReadFailure):
        read_config_file(selected)


def test_main_config_search_preserves_directory_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    earlier = tmp_path / "earlier"
    later = tmp_path / "later"
    earlier.mkdir()
    later.mkdir()
    earlier_toml = earlier / "appdaemon.toml"
    earlier_toml.write_text("[appdaemon]\ntime_zone = 'UTC'\n")
    (later / "appdaemon.yaml").write_text("appdaemon: {time_zone: UTC}\n")
    monkeypatch.setattr(appdaemon_main, "DEFAULT_CONFIG_PATHS", (earlier, later))

    selected, selected_dir = appdaemon_main.resolve_config_file(Namespace(config=None, configfile=None))

    assert selected == earlier_toml.resolve()
    assert selected_dir == earlier


def test_explicit_main_config_file_is_selected_exactly(tmp_path: Path):
    yaml_file = tmp_path / "appdaemon.yaml"
    toml_file = tmp_path / "appdaemon.toml"
    yaml_file.write_text("invalid: [")
    toml_file.write_text("[appdaemon]\ntime_zone = 'UTC'\n")

    selected, _ = appdaemon_main.resolve_config_file(Namespace(config=str(tmp_path), configfile=str(toml_file)))

    assert selected == toml_file.resolve()
