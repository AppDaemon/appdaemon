import asyncio
import os
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from appdaemon.app_management import _lifecycle_path
from appdaemon.http import HTTP
from appdaemon.models.config import MainConfig
from appdaemon.models.config.http import HTTPConfig
from pydantic import HttpUrl

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "generation_lifecycle_app"
OTHER_APP = "generation_lifecycle_other_app"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_retiring_generation_cannot_clean_replacement(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        old = apps.objects[APP_NAME]
        http = HTTP(
            ad,
            MainConfig(
                appdaemon=ad.config,
                http=HTTPConfig(url=HttpUrl("http://127.0.0.1:5050")),
            ),
        )
        monkeypatch.setattr(http, "stream_update", AsyncMock())
        ad.http = http

        async def callback(*_args, **_kwargs):
            return "ok", 200

        old.object.register_service("generation/test", callback)
        old_future = asyncio.get_running_loop().create_future()
        ad.futures.add_future(APP_NAME, old_future, old.id)
        await old.object.listen_event(callback, "generation-lifecycle-event")
        await old.object.listen_state(callback)
        await old.object.listen_log(callback)
        await old.object.run_in(callback, 600)
        await old.object.register_endpoint(callback, "generation-endpoint")
        await old.object.register_route(callback, "generation-route")

        entered = asyncio.Event()
        resume = asyncio.Event()
        calls = 0

        async def terminate(_self):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await resume.wait()

        monkeypatch.setattr(type(old.object), "terminate", terminate, raising=False)
        old_stop = asyncio.create_task(apps.stop_app(APP_NAME))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with pytest.raises(RuntimeError, match="generation is no longer active"):
                await ad.services.call_service(
                    "default",
                    "generation",
                    "test",
                    raise_errors=True,
                )
            assert await apps.stop_app(APP_NAME, delete=True)
            assert old_future.cancelled()

            assert await apps.create_app_object(APP_NAME) is not None
            await apps.start_app(APP_NAME)
            replacement = apps.objects[APP_NAME]
            assert replacement is not old and replacement.running

            replacement.object.register_service("generation/test", callback)
            assert await ad.services.call_service(
                "default",
                "generation",
                "test",
                raise_errors=True,
            ) == ("ok", 200)
            replacement_future = asyncio.get_running_loop().create_future()
            ad.futures.add_future(APP_NAME, replacement_future, replacement.id)
            await replacement.object.listen_event(callback, "generation-lifecycle-event")
            await replacement.object.listen_state(callback)
            await replacement.object.listen_log(callback)
            await replacement.object.run_in(callback, 600)
            await replacement.object.register_endpoint(callback, "generation-endpoint")
            await replacement.object.register_route(callback, "generation-route")

            with pytest.raises(RuntimeError, match="no longer active"):
                await old.object.listen_event(callback, "late-generation-event")
            with pytest.raises(RuntimeError, match="no longer active"):
                old.object.register_service("generation/late", callback)
        finally:
            resume.set()
            await old_stop
            http.executor.shutdown(wait=True)

        assert apps.objects.get(APP_NAME) is replacement
        assert APP_NAME in ad.callbacks.callbacks
        assert APP_NAME in ad.sched.schedule
        assert ad.services.list_app_services(APP_NAME)
        assert all(entry["id"] == replacement.id for entry in ad.callbacks.callbacks[APP_NAME].values())
        assert next(iter(http.app_endpoints[APP_NAME].values()))["objectid"] == replacement.id
        assert next(iter(http.app_routes[APP_NAME].values()))["objectid"] == replacement.id
        assert not replacement_future.cancelled()
        assert replacement.running
        assert await apps.get_state(APP_NAME) == "idle"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_derived_apis_share_the_app_generation(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "BaseHelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert apps.objects[APP_NAME].running
        app = apps.objects[APP_NAME].object
        mqtt = SimpleNamespace(
            api_module="appdaemon.plugins.mqtt.mqttapi", api_class="Mqtt", namespace="default", namespaces=[]
        )
        monkeypatch.setitem(ad.plugins.config, "MQTT", mqtt)

        async def callback(*_args, **_kwargs):
            pass

        derived = [app.get_ad_api(), await app.get_plugin_api("MQTT")]
        for api in derived:
            await api.listen_event(callback, "derived-api-event")

        await apps.restart_app(APP_NAME)

        for api in derived:
            with pytest.raises(RuntimeError, match="no longer active"):
                await api.listen_event(callback, "late-derived-api-event")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_restart_constructs_a_fresh_application_instance(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        old = apps.objects[APP_NAME]
        old.object.stale_instance_value = object()

        await apps.restart_app(APP_NAME)

        replacement = apps.objects[APP_NAME]
        assert replacement is not old
        assert replacement.id != old.id
        assert not hasattr(replacement.object, "stale_instance_value")
        assert replacement.running
        restart = next(operation for operation in reversed(apps.lifecycle_operations) if operation.requested == "restart")
        assert restart.status == "succeeded"
        assert restart.generation == old.id
        assert restart.result_generation == replacement.id


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_termination_blocks_replacement_generation(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        retiring = apps.objects[APP_NAME]

        async def fail_termination(_self):
            raise RuntimeError("termination failed")

        monkeypatch.setattr(type(retiring.object), "terminate", fail_termination, raising=False)

        assert not await apps.stop_app(APP_NAME, delete=True)
        assert apps.objects[APP_NAME] is retiring
        assert retiring.retiring
        assert retiring.running
        assert apps.lifecycle_operations[-1].status == "failed"

        await apps.restart_app(APP_NAME)
        assert apps.objects[APP_NAME] is retiring
        assert retiring.running
        restart = next(operation for operation in reversed(apps.lifecycle_operations) if operation.requested == "restart")
        assert restart.status == "blocked"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_observable_lifecycle_cycle_is_rejected(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        current = apps.objects[APP_NAME]
        token = _lifecycle_path.set((APP_NAME, "nested_app"))
        try:
            await apps.restart_app(APP_NAME)
        finally:
            _lifecycle_path.reset(token)

        restart = next(operation for operation in reversed(apps.lifecycle_operations) if operation.requested == "restart")
        assert restart.status == "conflict"
        assert restart.diagnostic == "LifecycleCycleError"
        assert apps.objects[APP_NAME] is current


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_independent_lifecycle_operations_do_not_wait_for_each_other_or_scanner(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        OTHER_APP: {"module": "hello", "class": "HelloWorld"},
    }
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        for app_name in configs:
            assert await apps.stop_app(app_name, delete=True)

        entered = {name: asyncio.Event() for name in configs}
        release = {name: asyncio.Event() for name in configs}
        original_initialize = apps.initialize_app

        async def gated_initialize(app_name: str) -> None:
            entered[app_name].set()
            await release[app_name].wait()
            await original_initialize(app_name)

        monkeypatch.setattr(apps, "initialize_app", gated_initialize)
        starts = [asyncio.create_task(apps._start_configured_app(app_name)) for app_name in configs]
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in entered.values())),
            timeout=1,
        )
        for event in release.values():
            event.set()
        await asyncio.gather(*starts)
        assert all(apps.is_app_running(app_name) for app_name in configs)

        assert await apps.stop_app(APP_NAME, delete=True)
        assert await apps.stop_app(OTHER_APP)
        assert not apps._scanner_active
        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_stop_apps = apps._stop_apps

        async def pause_scanner(*args, **kwargs):
            scanner_entered.set()
            await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        monkeypatch.setattr(apps, "_stop_apps", pause_scanner)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(scanner_entered.wait(), timeout=1)
            await asyncio.wait_for(apps._start_configured_app(OTHER_APP), timeout=1)
            assert apps.is_app_running(OTHER_APP)
        finally:
            scanner_release.set()
            await asyncio.wait_for(scanner, timeout=3)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_overlapping_scanner_requests_run_one_plan_at_a_time(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        entered = asyncio.Event()
        release = asyncio.Event()
        active_passes = 0
        maximum_active_passes = 0
        original_pass = apps._run_app_update_pass

        async def track_pass(request):
            nonlocal active_passes, maximum_active_passes
            active_passes += 1
            maximum_active_passes = max(maximum_active_passes, active_passes)
            try:
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                return await original_pass(request)
            finally:
                active_passes -= 1

        monkeypatch.setattr(apps, "_run_app_update_pass", track_pass)
        first = asyncio.create_task(apps.check_app_updates())
        await asyncio.wait_for(entered.wait(), timeout=1)
        second = asyncio.create_task(apps.check_app_updates())
        await asyncio.sleep(0)
        assert not second.done()
        assert len(apps._pending_scanner_requests) == 1

        release.set()
        await asyncio.gather(first, second)
        assert maximum_active_passes == 1
        assert not apps._scanner_active


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelled_scanner_plan_releases_queued_requests(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        entered = asyncio.Event()
        release = asyncio.Event()
        original_pass = apps._run_app_update_pass

        async def pause_first_pass(request):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await original_pass(request)

        monkeypatch.setattr(apps, "_run_app_update_pass", pause_first_pass)
        first = asyncio.create_task(apps.check_app_updates())
        await asyncio.wait_for(entered.wait(), timeout=1)
        second = asyncio.create_task(apps.check_app_updates())
        await asyncio.sleep(0)
        assert not second.done()

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, timeout=3)
        assert not apps._scanner_active


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_scanner_replans_after_generation_changes_during_planning(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "scanner_generation_plan.py"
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
        initial = apps.objects[APP_NAME]
        initial_mtime = apps.config_filecheck.mtimes[config]
        config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))

        planning = asyncio.Event()
        release = asyncio.Event()
        original_handle_sequence = apps._handle_sequence_change

        async def pause_after_config_plan(*args, **kwargs):
            await original_handle_sequence(*args, **kwargs)
            if not planning.is_set():
                planning.set()
                await release.wait()

        monkeypatch.setattr(apps, "_handle_sequence_change", pause_after_config_plan)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(planning.wait(), timeout=1)
            assert await apps.stop_app(APP_NAME, delete=True)
            assert await apps.create_app_object(APP_NAME) is not None
            await apps.start_app(APP_NAME)
            replacement = apps.objects[APP_NAME]
            assert replacement is not initial and replacement.running
        finally:
            release.set()
            await asyncio.wait_for(scanner, timeout=3)

        assert apps.objects[APP_NAME] is replacement
        assert replacement.running


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("change", ["config", "source"])
@pytest.mark.asyncio(loop_scope="session")
async def test_scanner_replans_when_inputs_change_during_a_plan(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    source = tmp_path / "scanner_plan_app.py"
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
        original = apps.objects[APP_NAME]

        if change == "config":
            initial_mtime = apps.config_filecheck.mtimes[config]
            config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
            os.utime(config, (initial_mtime + 1, initial_mtime + 1))
        else:
            initial_mtime = apps.python_filecheck.mtimes[source]
            source.write_text(source.read_text() + "\n# scanner plan revision 1\n")
            os.utime(source, (initial_mtime + 1, initial_mtime + 1))

        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_stop_apps = apps._stop_apps
        stop_results: list[bool] = []
        original_stop = apps.stop_app

        async def pause_first_stop(*args, **kwargs):
            if not scanner_entered.is_set():
                scanner_entered.set()
                await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        async def count_stop(app_name: str, *, delete: bool = False) -> bool:
            result = await original_stop(app_name, delete=delete)
            stop_results.append(result)
            return result

        monkeypatch.setattr(apps, "_stop_apps", pause_first_stop)
        monkeypatch.setattr(apps, "stop_app", count_stop)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(scanner_entered.wait(), timeout=1)
            if change == "config":
                latest_config = {**app_config, "revision": 2}
                config.write_text(yaml.safe_dump({APP_NAME: latest_config}))
                os.utime(config, (initial_mtime + 2, initial_mtime + 2))
            else:
                source.write_text(source.read_text() + "\n# scanner plan revision 2\n")
                os.utime(source, (initial_mtime + 2, initial_mtime + 2))
        finally:
            scanner_release.set()
            await asyncio.wait_for(scanner, timeout=3)

        replacement = apps.objects[APP_NAME]
        assert stop_results == [True]
        assert replacement is not original
        assert replacement.running
        if change == "config":
            assert apps.app_config.root[APP_NAME].revision == 2


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_stop_conflicts_with_a_reserved_scanner_transition(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "scanner_conflict_app.py"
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
        original = apps.objects[APP_NAME]
        initial_mtime = apps.config_filecheck.mtimes[config]
        config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))

        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_stop_apps = apps._stop_apps
        stop_results: list[bool] = []
        original_stop = apps.stop_app

        async def pause_scanner(*args, **kwargs):
            scanner_entered.set()
            await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        async def count_stop(app_name: str, *, delete: bool = False) -> bool:
            result = await original_stop(app_name, delete=delete)
            stop_results.append(result)
            return result

        monkeypatch.setattr(apps, "_stop_apps", pause_scanner)
        monkeypatch.setattr(apps, "stop_app", count_stop)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(scanner_entered.wait(), timeout=1)
            assert not await apps.stop_app(APP_NAME)
            assert apps.lifecycle_operations[-1].status == "conflict"
        finally:
            scanner_release.set()
            await asyncio.wait_for(scanner, timeout=3)

        replacement = apps.objects[APP_NAME]
        assert stop_results == [False, True]
        assert replacement is not original
        assert replacement.running
        assert not replacement.manually_stopped


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("failure", ["termination", "cleanup"])
@pytest.mark.asyncio(loop_scope="session")
async def test_scanner_update_does_not_replace_an_app_after_stop_failure(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    source = tmp_path / "scanner_failed_stop.py"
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
        retiring = apps.objects[APP_NAME]
        initial_mtime = apps.config_filecheck.mtimes[config]
        config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))

        if failure == "termination":

            async def fail_termination():
                raise RuntimeError("termination failed")

            monkeypatch.setattr(retiring.object, "terminate", fail_termination, raising=False)
        else:
            original_clear = ad.callbacks.clear_callbacks

            def fail_cleanup(*_args, **_kwargs):
                raise RuntimeError("cleanup failed")

            monkeypatch.setattr(ad.callbacks, "clear_callbacks", fail_cleanup)

        await apps.check_app_updates()

        if failure == "termination":
            monkeypatch.setattr(retiring.object, "terminate", None, raising=False)
        else:
            monkeypatch.setattr(ad.callbacks, "clear_callbacks", original_clear)

        assert apps.objects[APP_NAME] is retiring
        assert retiring.running
        assert retiring.retiring
        assert apps.lifecycle_operations[-1].status == "failed"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_cleanup_failure_is_reported_after_other_resources_are_cleaned(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        managed = apps.objects[APP_NAME]

        async def callback(*_args, **_kwargs):
            pass

        await managed.object.listen_event(callback, "cleanup-failure-event")
        await managed.object.run_in(callback, 600)
        managed.object.register_service("cleanup/failure", callback)
        pending = asyncio.get_running_loop().create_future()
        ad.futures.add_future(APP_NAME, pending, managed.id)
        original_clear = ad.callbacks.clear_callbacks

        async def fail_callback_cleanup(*_args, **_kwargs):
            raise RuntimeError("callback cleanup failed")

        monkeypatch.setattr(ad.callbacks, "clear_callbacks", fail_callback_cleanup)

        assert not await apps.stop_app(APP_NAME, delete=True)
        assert apps.objects[APP_NAME] is managed
        assert managed.retiring
        assert pending.cancelled()
        assert APP_NAME not in ad.sched.schedule
        assert not ad.services.list_app_services(APP_NAME)
        assert apps.lifecycle_operations[-1].status == "failed"
        monkeypatch.setattr(ad.callbacks, "clear_callbacks", original_clear)
