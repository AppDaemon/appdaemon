import asyncio
import os
import threading
from pathlib import Path
from shutil import copyfile
from unittest.mock import AsyncMock

import pytest
import yaml
from appdaemon import app_management
from appdaemon.exceptions import ConfigReadFailure, InitializationFail
from appdaemon.http import HTTP
from appdaemon.models.config import MainConfig
from appdaemon.models.config.http import HTTPConfig
from appdaemon.models.internal.app_management import UpdateMode
from appdaemon.utils.file import read_config_file, write_config_file
from pydantic import HttpUrl

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "service_app"
DEPENDENCY = "service_dependency"
CREATED_APP = "service_created_app"


async def call_app_service(ad, service: str, app: str, **kwargs):
    return await ad.services.call_service(
        namespace="admin",
        domain="app",
        service=service,
        data={"app": app, **kwargs},
    )


def track_app_starts(monkeypatch, apps, tracked: dict[str, asyncio.Event]) -> None:
    original_start_app = apps.start_app

    async def start_and_signal(app_name: str) -> None:
        try:
            await original_start_app(app_name)
        finally:
            if app_name in tracked:
                tracked[app_name].set()

    monkeypatch.setattr(apps, "start_app", start_and_signal)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_config_services_work_without_managed_app(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
) -> None:
    config = tmp_path / "apps.yaml"
    app_config = {"module": "hello", "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        ad.plugins.plugin_objs["default"] = {"object": None, "active": False, "name": "default"}
        await ad.app_management.check_app_updates(plugin_ns="default", mode=UpdateMode.PLUGIN_FAILED)
        await ad.app_management.remove_entity(APP_NAME)
        assert APP_NAME not in ad.app_management.objects

        assert await call_app_service(ad, "edit", APP_NAME, test_option="edited")
        assert await call_app_service(ad, "disable", APP_NAME)
        assert yaml.safe_load(config.read_text())[APP_NAME] == {**app_config, "test_option": "edited", "disable": True}
        assert await call_app_service(ad, "enable", APP_NAME)
        assert yaml.safe_load(config.read_text())[APP_NAME] == {**app_config, "test_option": "edited", "disable": False}
        assert await call_app_service(ad, "remove", APP_NAME)
        assert not config.exists()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("change", ["config", "service"])
@pytest.mark.asyncio(loop_scope="session")
async def test_disabling_running_app_stops_dependents_and_reenabling_restores_them(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    source = tmp_path / "disable_transition_app.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    base = {"module": source.stem, "class": "HelloWorld"}
    configs = {
        APP_NAME: base.copy(),
        DEPENDENCY: {**base, "dependencies": [APP_NAME]},
        CREATED_APP: base.copy(),
    }
    config.write_text(yaml.safe_dump(configs))
    initial = {name: {**cfg, "config_path": config} for name, cfg in configs.items()}

    async with configured_appdaemon(app_cfgs=initial, extra_ad_cfg={"app_dir": tmp_path}) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert all(apps.is_app_running(name) for name in configs)
        independent = apps.get_app(CREATED_APP)
        stop_order = []
        original_stop = apps.stop_app

        async def record_stop(app_name: str, *, delete: bool = False) -> bool:
            stop_order.append(app_name)
            return await original_stop(app_name, delete=delete)

        monkeypatch.setattr(apps, "stop_app", record_stop)
        async with apps.check_updates_lock:
            mtime = apps.config_filecheck.mtimes[config]
            if change == "config":
                configs[APP_NAME]["disable"] = 1
                config.write_text(yaml.safe_dump(configs))
            else:
                assert await call_app_service(ad, "disable", APP_NAME)
            os.utime(config, (mtime + 1, mtime + 1))
        await apps.check_app_updates()

        assert stop_order == [DEPENDENCY, APP_NAME]
        assert not apps.is_app_running(APP_NAME)
        assert not apps.is_app_running(DEPENDENCY)
        assert apps.is_app_running(CREATED_APP)
        assert apps.get_app(CREATED_APP) is independent

        async with apps.check_updates_lock:
            mtime = apps.config_filecheck.mtimes[config]
            if change == "config":
                configs[APP_NAME]["disable"] = False
                config.write_text(yaml.safe_dump(configs))
            else:
                assert await call_app_service(ad, "enable", APP_NAME)
            os.utime(config, (mtime + 1, mtime + 1))
        await apps.check_app_updates()

        assert all(apps.is_app_running(name) for name in configs)
        assert apps.get_app(CREATED_APP) is independent


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_editing_already_disabled_app_does_not_stop_manual_start(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
) -> None:
    source = tmp_path / "disable_manual_app.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld", "disable": True}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert not apps.is_app_running(APP_NAME)
        assert await apps.create_app_object(APP_NAME) is not None
        await apps.start_app(APP_NAME)
        original = apps.get_app(APP_NAME)
        async with apps.check_updates_lock:
            mtime = apps.config_filecheck.mtimes[config]
            config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "option": "changed"}}))
            os.utime(config, (mtime + 1, mtime + 1))
        await apps.check_app_updates()
        assert apps.is_app_running(APP_NAME)
        assert apps.get_app(APP_NAME) is original


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("async_initialize", [False, True])
@pytest.mark.parametrize("http_enabled", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_initialization_cleans_resources_before_retry(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    async_initialize: bool,
    http_enabled: bool,
) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}
    http = None
    try:
        async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
            await ad.utility.app_update_event.wait()
            apps = ad.app_management
            assert await apps.stop_app(APP_NAME)
            app = apps.get_app(APP_NAME)
            if http_enabled:
                http = HTTP(ad, MainConfig(appdaemon=ad.config, http=HTTPConfig(url=HttpUrl("http://127.0.0.1:5050"))))
                monkeypatch.setattr(http, "stream_update", AsyncMock())
                ad.http = http

            async def callback(*args, **kwargs):
                return "ok", 200

            if http is not None:
                await http.register_endpoint(callback, "other-endpoint", CREATED_APP)
                await http.register_route(callback, "other-route", CREATED_APP)
            pending = asyncio.get_running_loop().create_future()
            ad.futures.add_future(APP_NAME, pending)
            attempts = 0
            terminated = []

            def terminate(self):
                terminated.append(True)

            def initialize(self):
                nonlocal attempts
                attempts += 1
                self.register_endpoint(callback, "failed-app-endpoint")
                self.register_route(callback, "failed-app-route")
                self.listen_event(callback, "failure-test-event")
                self.run_in(callback, 600)
                self.register_service("failure/test", callback)
                if attempts == 1:
                    raise ValueError("initialization failed after registration")

            async def initialize_async(self):
                nonlocal attempts
                attempts += 1
                await self.register_endpoint(callback, "failed-app-endpoint")
                await self.register_route(callback, "failed-app-route")
                await self.listen_event(callback, "failure-test-event")
                await self.run_in(callback, 600)
                self.register_service("failure/test", callback)
                if attempts == 1:
                    raise ValueError("initialization failed after registration")

            monkeypatch.setattr(type(app), "initialize", initialize_async if async_initialize else initialize)
            monkeypatch.setattr(type(app), "terminate", terminate, raising=False)

            with pytest.raises(InitializationFail) as exc_info:
                await apps.start_app(APP_NAME)
            assert isinstance(exc_info.value.__cause__, ValueError)
            assert not terminated
            assert not apps.is_app_running(APP_NAME)
            assert await apps.get_state(APP_NAME) == "initialize_error"
            if http is not None:
                assert APP_NAME not in http.app_endpoints
                assert APP_NAME not in http.app_routes
                assert CREATED_APP in http.app_endpoints
                assert CREATED_APP in http.app_routes
            assert APP_NAME not in ad.callbacks.callbacks
            assert APP_NAME not in ad.sched.schedule
            assert not ad.services.list_app_services(APP_NAME)
            assert pending.cancelled()

            await apps.start_app(APP_NAME)
            assert apps.is_app_running(APP_NAME)
            if http is not None:
                assert len(http.app_endpoints[APP_NAME]) == 1
                assert len(http.app_routes[APP_NAME]) == 1
            assert not terminated
    finally:
        if http is not None:
            http.executor.shutdown(wait=True)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("extension", ["yaml", "toml"])
@pytest.mark.asyncio(loop_scope="session")
async def test_config_services_preserve_references(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
) -> None:
    config = tmp_path / f"apps.{extension}"
    secrets = tmp_path / f"secrets.{extension}"
    if extension == "yaml":
        config.write_text(
            f"{APP_NAME}:\n  module: hello\n  class: HelloWorld\n"
            "  credential: !secret service_key\nsibling:\n  credential: !secret service_key\n"
            "  mapping:\n    !env_var SERVICE_CONFIG_KEY: tagged\n    '!env_var SERVICE_CONFIG_KEY': literal\n"
        )
        monkeypatch.setenv("SERVICE_CONFIG_KEY", "resolved-key")
        secrets.write_text("service_key: synthetic-reference-value\n")
    else:
        config.write_text(
            f'[{APP_NAME}]\nmodule = "hello"\nclass = "HelloWorld"\n'
            'credential = "!secret service_key"\n[sibling]\ncredential = "!secret service_key"\n'
        )
        secrets.write_text('service_key = "synthetic-reference-value"\n')

    loaded = read_config_file(config)
    assert loaded is not None
    app_config = {**loaded[APP_NAME], "config_path": config}
    async with configured_appdaemon(app_cfgs={APP_NAME: app_config}) as (ad, _):
        await ad.utility.app_update_event.wait()
        edited_event = asyncio.get_running_loop().create_future()
        process_event = ad.events.process_event

        async def record_event(namespace, event):
            await process_event(namespace, event)
            if event["event_type"] == "app_edited":
                edited_event.set_result(event["data"])

        monkeypatch.setattr(ad.events, "process_event", record_event)
        assert await call_app_service(ad, "edit", APP_NAME, test_option="edited")
        assert await asyncio.wait_for(edited_event, timeout=1) == {"app": APP_NAME, "test_option": "edited"}
        edited = config.read_text()
        assert edited.count("!secret") == edited.count("service_key") == 2
        assert "synthetic-reference-value" not in edited
        edited_config = read_config_file(config)
        assert edited_config == {**loaded, APP_NAME: {**loaded[APP_NAME], "test_option": "edited"}}

        assert await call_app_service(ad, "remove", APP_NAME)
        remaining = config.read_text()
        assert APP_NAME not in remaining
        assert remaining.count("!secret") == remaining.count("service_key") == 1
        assert "synthetic-reference-value" not in remaining
        assert read_config_file(config) == {"sibling": loaded["sibling"]}


CREATE_YAML = """\
global_modules:
- helpers
sibling:
  module: hello
  class: HelloWorld
  credential: !secret 'service_key'
  room: Küche
  mapping:
    !env_var 'SERVICE_CONFIG_KEY': tagged
included: !include 'INCLUDED_FILE'
library:
  module: helpers
  global: true
sequence:
  hall:
    name: Hall
    steps:
    - sleep: 1
"""
CREATE_TOML = """\
global_modules = [
    "helpers",
]

[sibling]
module = "hello"
class = "HelloWorld"
credential = "!secret service_key"
room = "Küche"
user = "!env SERVICE_CONFIG_KEY"

[library]
module = "helpers"
global = true

[sequence.hall]
name = "Hall"
steps = [
    { sleep = 1 },
]
"""


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize(
    ("extension", "original", "added"),
    [
        ("yaml", CREATE_YAML, f"{CREATED_APP}:\n  module: hello\n  class: HelloWorld\n"),
        ("toml", CREATE_TOML, f'\n[{CREATED_APP}]\nmodule = "hello"\nclass = "HelloWorld"\n'),
        ("yaml", "# No apps yet\n", f"{CREATED_APP}:\n  module: hello\n  class: HelloWorld\n"),
    ],
    ids=["yaml", "toml", "only_comments"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_create_keeps_existing_config(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
    original: str,
    added: str,
) -> None:
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        monkeypatch.setenv("SERVICE_CONFIG_KEY", "resolved-key")
        (tmp_path / "secrets.yaml").write_text("service_key: resolved-secret\n")
        (tmp_path / "secrets.toml").write_text('service_key = "resolved-secret"\n')
        included = tmp_path / "included.yaml"
        included.write_text("module: hello\nclass: HelloWorld\n")
        original = original.replace("INCLUDED_FILE", str(included))
        config = tmp_path / f"apps.{extension}"
        config.write_text(original, encoding="utf-8")
        await call_app_service(
            ad,
            "create",
            CREATED_APP,
            module="hello",
            **{"class": "HelloWorld", "app_dir": str(tmp_path), "app_file": config.name},
        )
        kept = "" if original.startswith("#") else original
        assert config.read_text(encoding="utf-8") == kept + added


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_changes_at_the_same_time_are_all_kept(configured_appdaemon: ConfiguredAppDaemonFunc, tmp_path: Path) -> None:
    config = tmp_path / "apps.yaml"
    app = {"module": "hello", "class": "HelloWorld"}
    app_cfgs = {name: {**app, "config_path": config} for name in ("edited", "removed")}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        config.write_text(yaml.dump({"edited": app, "removed": app, "kept": app}))
        apps = ad.app_management
        created = [f"created_{i}" for i in range(5)]
        await asyncio.gather(
            apps.edit_app("edited", room="kitchen"),
            apps.remove_app("removed"),
            *(apps.create_app(name, **app, app_dir=str(tmp_path), app_file=config.name) for name in created),
        )
        assert read_config_file(config) == {"edited": {**app, "room": "kitchen"}, "kept": app} | dict.fromkeys(created, app)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_config_is_not_read_while_it_is_written(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = tmp_path / "apps.yaml"
    app = {"module": "hello", "class": "HelloWorld"}
    emptied, finish = threading.Event(), threading.Event()

    def slow_write(file: Path, **kwargs) -> None:
        file.write_text("")
        emptied.set()
        assert finish.wait(timeout=5)
        write_config_file(file, **kwargs)

    async with configured_appdaemon(app_cfgs={"edited": {**app, "config_path": config}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        config.write_text(yaml.dump({"edited": app, "kept": app}))
        monkeypatch.setattr(app_management, "write_config_file", slow_write)

        edit = asyncio.ensure_future(ad.app_management.edit_app("edited", room="kitchen"))
        assert await asyncio.to_thread(emptied.wait, 5)
        read = asyncio.create_task(ad.app_management.read_all([config]))
        await asyncio.wait([read], timeout=0.2)  # Without the lock, this is enough time to read the empty file
        finish.set()

        assert await edit
        assert (await read).app_names() == {"edited", "kept"}


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_create_does_not_replace_invalid_config(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
) -> None:
    async with configured_appdaemon(app_cfgs={}) as (ad, _):
        await ad.utility.app_update_event.wait()
        config = tmp_path / "apps.yaml"
        config.write_text("- not\n- a mapping\n")
        with pytest.raises(ConfigReadFailure):
            await ad.app_management.create_app(
                CREATED_APP,
                module="hello",
                **{"class": "HelloWorld", "app_dir": str(tmp_path), "app_file": config.name},
            )
        assert config.read_text() == "- not\n- a mapping\n"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("service", ["start", "restart"])
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_and_restart_recreate_missing_configured_app(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert await apps.stop_app(APP_NAME, delete=True)

        async def reject_termination(*args, **kwargs):
            pytest.fail("A newly created app must not terminate before its first initialize")

        with monkeypatch.context() as patch:
            patch.setattr(apps, "terminate_app", reject_termination)
            started = asyncio.Event()
            track_app_starts(patch, apps, {APP_NAME: started})
            await call_app_service(ad, service, APP_NAME)
            await asyncio.wait_for(started.wait(), timeout=1)

        assert apps.is_app_running(APP_NAME)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_keeps_disabled_semantics_and_clears_cancelled_seed(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld", "disable": True}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert APP_NAME not in apps.objects
        apps.cancelled_app_start_seeds.add(APP_NAME)

        await apps.check_app_updates()
        assert APP_NAME not in apps.objects, "automatic starts must honor cancellation"

        started = asyncio.Event()
        track_app_starts(monkeypatch, apps, {APP_NAME: started})
        await call_app_service(ad, "start", APP_NAME)
        await asyncio.wait_for(started.wait(), timeout=1)

        assert apps.is_app_running(APP_NAME), "manual start must still allow disabled apps"
        assert ad.threading.get_thread("thread-0").is_alive()
        assert APP_NAME not in apps.cancelled_app_start_seeds


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_initialization_waits_for_all_plugins(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert await apps.stop_app(APP_NAME, delete=True)

        ad.plugins.plugin_objs["down"] = {"object": None, "active": False, "name": "down"}
        await call_app_service(ad, "start", APP_NAME)
        await asyncio.sleep(0)
        assert APP_NAME not in apps.objects, "manual start must not recreate apps during an outage"

        await call_app_service(
            ad,
            "create",
            CREATED_APP,
            module="hello",
            **{"class": "HelloWorld", "write_app_file": False},
        )
        assert not apps.is_app_running(CREATED_APP), "manual create must not initialize during an outage"

        ad.plugins.plugin_objs["down"]["active"] = True
        started = {APP_NAME: asyncio.Event(), CREATED_APP: asyncio.Event()}
        track_app_starts(monkeypatch, apps, started)
        await call_app_service(ad, "start", APP_NAME)
        await asyncio.wait_for(started[APP_NAME].wait(), timeout=1)
        await call_app_service(ad, "start", CREATED_APP)
        await asyncio.wait_for(started[CREATED_APP].wait(), timeout=1)

        assert apps.is_app_running(APP_NAME)
        assert apps.is_app_running(CREATED_APP)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_does_not_initialize_with_stopped_dependency(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_cfgs = {
        DEPENDENCY: {"module": "hello", "class": "HelloWorld"},
        APP_NAME: {
            "module": "hello",
            "class": "HelloWorld",
            "dependencies": [DEPENDENCY],
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert await apps.stop_app(APP_NAME, delete=True)
        assert await apps.stop_app(DEPENDENCY)

        attempts = {APP_NAME: asyncio.Event(), DEPENDENCY: asyncio.Event()}
        original_start = apps._start_configured_app

        async def track_attempt(app_name: str, **kwargs) -> None:
            try:
                await original_start(app_name, **kwargs)
            finally:
                attempts[app_name].set()

        monkeypatch.setattr(apps, "_start_configured_app", track_attempt)
        await call_app_service(ad, "start", APP_NAME)
        await asyncio.wait_for(attempts[APP_NAME].wait(), timeout=1)
        assert APP_NAME not in apps.objects

        await call_app_service(ad, "start", DEPENDENCY)
        await asyncio.wait_for(attempts[DEPENDENCY].wait(), timeout=1)
        attempts[APP_NAME].clear()
        await call_app_service(ad, "start", APP_NAME)
        await asyncio.wait_for(attempts[APP_NAME].wait(), timeout=1)

        assert apps.is_app_running(DEPENDENCY)
        assert apps.is_app_running(APP_NAME)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_does_not_recreate_deleted_cached_source(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
) -> None:
    source = tmp_path / "manual_service_deleted_source.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert await ad.app_management.stop_app(APP_NAME, delete=True)
        source.unlink()

        await call_app_service(ad, "start", APP_NAME)
        await asyncio.sleep(0)
        async with ad.app_management.check_updates_lock:
            pass

        assert APP_NAME not in ad.app_management.objects


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("outer_start", ["service", "scanner"])
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_hook_can_wait_for_another_app_initialized(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    outer_start: str,
) -> None:
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        CREATED_APP: {"module": "hello", "class": "HelloWorld"},
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        await apps.stop_app(APP_NAME, delete=outer_start == "scanner")
        await apps.stop_app(CREATED_APP)

        initialized = asyncio.Event()
        original_process_event = ad.events.process_event

        async def watch_initialized(namespace, event):
            await original_process_event(namespace, event)
            if (
                namespace == "admin"
                and event.get("event_type") == "app_initialized"
                and event.get("data", {}).get("app") == CREATED_APP
            ):
                initialized.set()

        monkeypatch.setattr(ad.events, "process_event", watch_initialized)

        original_initialize = apps.initialize_app

        async def initialize_outer(app_name: str) -> None:
            if app_name == APP_NAME:
                await call_app_service(ad, "start", CREATED_APP)
                await asyncio.wait_for(initialized.wait(), timeout=1)
            await original_initialize(app_name)

        monkeypatch.setattr(apps, "initialize_app", initialize_outer)
        started = {APP_NAME: asyncio.Event(), CREATED_APP: asyncio.Event()}
        track_app_starts(monkeypatch, apps, started)

        if outer_start == "scanner":
            await apps.check_app_updates()
        else:
            await call_app_service(ad, "start", APP_NAME)
        await asyncio.wait_for(started[APP_NAME].wait(), timeout=1)
        await asyncio.wait_for(started[CREATED_APP].wait(), timeout=1)

        assert apps.is_app_running(APP_NAME)
        assert apps.is_app_running(CREATED_APP)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("service", ["start", "restart"])
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_and_restart_respect_disabled_app_management(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        original_object = apps.get_app(APP_NAME)
        if service == "start":
            assert await apps.stop_app(APP_NAME, delete=True)

        ad.apps_enabled = False
        finished = asyncio.Event()
        original_start = apps._start_configured_app

        async def watch_start(app_name: str, **kwargs) -> None:
            try:
                await original_start(app_name, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(apps, "_start_configured_app", watch_start)
        await call_app_service(ad, service, APP_NAME)
        await asyncio.wait_for(finished.wait(), timeout=1)

        if service == "start":
            assert APP_NAME not in apps.objects
        else:
            assert apps.get_app(APP_NAME) is original_object
            assert apps.is_app_running(APP_NAME)

        ad.apps_enabled = True


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_start_does_not_restart_existing_object_without_cached_source(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "manual_service_existing_deleted_source.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert await apps.stop_app(APP_NAME)
        existing_object = apps.get_app(APP_NAME)
        source.unlink()

        finished = asyncio.Event()
        original_start = apps._start_configured_app

        async def watch_start(app_name: str, **kwargs) -> None:
            try:
                await original_start(app_name, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(apps, "_start_configured_app", watch_start)
        await call_app_service(ad, "start", APP_NAME)
        await asyncio.wait_for(finished.wait(), timeout=1)

        assert apps.get_app(APP_NAME) is existing_object
        assert not apps.is_app_running(APP_NAME)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_stop_cancels_start_waiting_for_scanner_lock(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_cfgs = {APP_NAME: {"module": "hello", "class": "HelloWorld"}}

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert await apps.stop_app(APP_NAME, delete=True)

        waiting = asyncio.Event()
        finished = asyncio.Event()
        original_start = apps._start_configured_app

        async def track_start(app_name: str, **kwargs) -> None:
            waiting.set()
            try:
                await original_start(app_name, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(apps, "_start_configured_app", track_start)
        original_stop = apps.stop_app
        stopped = asyncio.Event()

        async def track_stop(app_name: str, *, delete: bool = False) -> bool:
            result = await original_stop(app_name, delete=delete)
            stopped.set()
            return result

        monkeypatch.setattr(apps, "stop_app", track_stop)
        async with apps.check_updates_lock:
            await call_app_service(ad, "start", APP_NAME)
            await asyncio.wait_for(waiting.wait(), timeout=1)
            assert APP_NAME in apps.pending_app_start_reservations
            await call_app_service(ad, "stop", APP_NAME)
            await asyncio.wait_for(stopped.wait(), timeout=1)

        await asyncio.wait_for(finished.wait(), timeout=1)
        assert APP_NAME not in apps.objects
