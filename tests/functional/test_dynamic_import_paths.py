import importlib
import os
import sys
from pathlib import Path
from shutil import copyfile

import pytest
import yaml

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


async def test_startup_does_not_eagerly_import_unrelated_or_lazy_modules(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", sys.path.copy())
    main, top, lazy, unrelated, other_importer, disabled = (
        "import_regression_app",
        "import_regression_top",
        "import_regression_lazy",
        "import_regression_unused",
        "import_regression_other_importer",
        "import_regression_disabled",
    )
    (tmp_path / f"{main}.py").write_text(
        f"import {top}\n"
        "from appdaemon.adapi import ADAPI\n"
        "class Example(ADAPI):\n"
        "    def initialize(self): pass\n"
        "    def load_lazy(self):\n"
        f"        import {lazy}\n"
    )
    (tmp_path / f"{top}.py").write_text("value = 1\n")
    (tmp_path / f"{lazy}.py").write_text("value = 2\n")
    (tmp_path / f"{unrelated}.py").write_text("value = 3\n")
    (tmp_path / f"{other_importer}.py").write_text(f"import {top}\n")
    (tmp_path / f"{disabled}.py").write_text("value = 4\n")
    config = tmp_path / "apps.yaml"
    app_config = {"module": main, "class": "Example"}
    disabled_config = {"module": disabled, "class": "Example", "disable": True}
    config.write_text(yaml.safe_dump({"example": app_config, "disabled": disabled_config}))

    try:
        async with configured_appdaemon(
            app_cfgs={"example": {**app_config, "config_path": config}, "disabled": {**disabled_config, "config_path": config}},
            extra_ad_cfg={"app_dir": tmp_path},
        ) as (ad, _):
            await ad.utility.app_update_event.wait()
            assert ad.app_management.is_app_running("example")
            assert main in sys.modules
            assert top in sys.modules
            assert lazy not in sys.modules
            assert unrelated not in sys.modules
            assert other_importer not in sys.modules
            assert disabled not in sys.modules
            ad.app_management.objects["example"].object.load_lazy()
            assert lazy in sys.modules
    finally:
        for module in (main, top, lazy, unrelated, other_importer, disabled):
            sys.modules.pop(module, None)


@pytest.mark.parametrize("import_method", ["default", "expert", "legacy"])
@pytest.mark.parametrize("layout", ["module", "cached_namespace", "package"])
async def test_new_app_directory_is_importable_and_reloadable(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    import_method: str,
    layout: str,
) -> None:
    monkeypatch.setattr(sys, "path", sys.path.copy())
    app_name = "dynamic_path_app"
    module_name = "dynamic_path_module"
    package_name = "dynamic_path_package"
    import_path = tmp_path / "new_directory"
    if layout == "cached_namespace":
        import_path = tmp_path / module_name
    configured_module = f"{package_name}.{module_name}" if layout == "package" else module_name

    try:
        async with configured_appdaemon(
            extra_ad_cfg={"app_dir": tmp_path, "import_method": import_method},
        ) as (ad, _):
            await ad.utility.app_update_event.wait()
            apps = ad.app_management

            async with apps.check_updates_lock:
                import_path.mkdir()
                source_dir = import_path
                if layout == "package":
                    source_dir = import_path / package_name
                    source_dir.mkdir()
                    (source_dir / "__init__.py").write_text("")
                source = source_dir / f"{module_name}.py"
                copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)

                cached = None
                if layout == "cached_namespace":
                    importlib.invalidate_caches()
                    cached = importlib.import_module(module_name)
                    assert cached.__file__ is None

                config = tmp_path / "apps.yaml"
                config.write_text(yaml.safe_dump({app_name: {"module": configured_module, "class": "HelloWorld"}}))

            await apps.check_app_updates()
            assert apps.is_app_running(app_name)
            assert Path(sys.modules[configured_module].__file__) == source
            if cached is not None:
                assert sys.modules[module_name] is cached

            previous_app = apps.objects[app_name].object
            old_mtime = source.stat().st_mtime
            source.write_text(source.read_text() + "\n# Trigger a reload\n")
            os.utime(source, (old_mtime + 2, old_mtime + 2))
            await apps.check_app_updates()
            assert apps.is_app_running(app_name)
            assert apps.objects[app_name].object is not previous_app
            assert sys.path.count(str(tmp_path)) == 1
            assert sys.path.count(str(import_path)) == 1
    finally:
        sys.modules.pop(module_name, None)
        sys.modules.pop(f"{package_name}.{module_name}", None)
        sys.modules.pop(package_name, None)


async def test_new_app_directory_preserves_running_apps_and_configured_paths(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", sys.path.copy())
    existing_module = "dynamic_path_existing"
    new_module = "dynamic_path_later"
    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    extra_path = tmp_path / "extra"
    extra_path.mkdir()
    hello = Path(__file__).parents[1] / "conf/apps/hello.py"
    copyfile(hello, existing_dir / f"{existing_module}.py")
    config = tmp_path / "apps.yaml"
    app_config = {"existing_app": {"module": existing_module, "class": "HelloWorld"}}
    config.write_text(yaml.safe_dump(app_config))

    try:
        async with configured_appdaemon(
            app_cfgs={"existing_app": {**app_config["existing_app"], "config_path": config}},
            extra_ad_cfg={"app_dir": tmp_path, "import_paths": [extra_path]},
        ) as (ad, _):
            await ad.utility.app_update_event.wait()
            apps = ad.app_management
            assert apps.is_app_running("existing_app")
            existing_app = apps.objects["existing_app"].object
            existing_import = sys.modules[existing_module]
            extra_path_count = sys.path.count(str(extra_path))
            assert extra_path_count > 0

            async with apps.check_updates_lock:
                new_dir = tmp_path / "later"
                new_dir.mkdir()
                copyfile(hello, new_dir / f"{new_module}.py")
                app_config["new_app"] = {"module": new_module, "class": "HelloWorld"}
                config.write_text(yaml.safe_dump(app_config))

            await apps.check_app_updates()
            assert apps.is_app_running("new_app")
            assert apps.objects["existing_app"].object is existing_app
            assert sys.modules[existing_module] is existing_import
            assert sys.path.count(str(extra_path)) == extra_path_count
            assert sys.path.count(str(existing_dir)) == 1
            assert sys.path.count(str(new_dir)) == 1
    finally:
        sys.modules.pop(existing_module, None)
        sys.modules.pop(new_module, None)


async def test_new_module_recovers_app_configured_before_its_source(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", sys.path.copy())
    module_name = "dynamic_path_late_source"
    unrelated = "dynamic_path_late_unrelated"
    app_name = "late_source_app"

    try:
        async with configured_appdaemon(extra_ad_cfg={"app_dir": tmp_path}) as (ad, _):
            await ad.utility.app_update_event.wait()
            apps = ad.app_management
            async with apps.check_updates_lock:
                module_dir = tmp_path / module_name
                module_dir.mkdir()
                (tmp_path / "apps.yaml").write_text(
                    yaml.safe_dump({app_name: {"module": module_name, "class": "HelloWorld"}})
                )

            await apps.check_app_updates()
            assert not apps.is_app_running(app_name)
            assert await apps.get_state(app_name) == "compile_error"
            assert sys.modules[module_name].__file__ is None

            source = module_dir / f"{module_name}.py"
            async with apps.check_updates_lock:
                copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
                (tmp_path / f"{unrelated}.py").write_text("value = 1\n")
            await apps.check_app_updates()

            assert apps.is_app_running(app_name)
            assert Path(sys.modules[module_name].__file__) == source
            assert unrelated not in sys.modules
    finally:
        sys.modules.pop(module_name, None)
        sys.modules.pop(unrelated, None)


async def test_new_missing_dependency_recovers_app_without_importing_unrelated_file(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "path", sys.path.copy())
    main, missing, unrelated = "import_recovery_app", "import_recovery_missing", "import_recovery_unused"
    (tmp_path / f"{main}.py").write_text(
        f"import {missing}\n"
        "from appdaemon.adapi import ADAPI\n"
        "class Example(ADAPI):\n"
        "    def initialize(self): pass\n"
    )
    (tmp_path / f"{missing}.py").write_text("value = 1\n")
    config = tmp_path / "apps.yaml"
    app_config = {"module": main, "class": "Example"}
    config.write_text(yaml.safe_dump({"example": app_config}))
    try:
        async with configured_appdaemon(
            app_cfgs={"example": {**app_config, "config_path": config}},
            extra_ad_cfg={"app_dir": tmp_path},
        ) as (ad, _):
            await ad.utility.app_update_event.wait()
            apps = ad.app_management
            assert apps.is_app_running("example")
            async with apps.check_updates_lock:
                (tmp_path / f"{missing}.py").unlink()
            await apps.check_app_updates()
            assert not apps.is_app_running("example")
            async with apps.check_updates_lock:
                (tmp_path / f"{missing}.py").write_text("value = 1\n")
                (tmp_path / f"{unrelated}.py").write_text("value = 2\n")

            await apps.check_app_updates()

            assert apps.is_app_running("example")
            assert missing in sys.modules
            assert unrelated not in sys.modules
    finally:
        for module in (main, missing, unrelated):
            sys.modules.pop(module, None)
