import asyncio

import pytest


@pytest.mark.asyncio(loop_scope="session")
async def test_old_stop_does_not_clean_up_replacement(configured_appdaemon, monkeypatch):
    name = "generation_race_app"
    async with configured_appdaemon(
        app_cfgs={name: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        old = apps.objects[name]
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
        old_stop = asyncio.create_task(apps.stop_app(name))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert await apps.stop_app(name, delete=True)
            assert await apps.create_app_object(name) is not None
            await apps.start_app(name)
            replacement = apps.objects[name]
            assert replacement is not old and replacement.running

            async def callback(*_args, **_kwargs):
                pass

            await replacement.object.listen_event(callback, "generation-race-event")
            await replacement.object.run_in(callback, 600)
            assert name in ad.callbacks.callbacks
            assert name in ad.sched.schedule
        finally:
            resume.set()
            await old_stop

        assert apps.objects.get(name) is replacement
        assert (
            name in ad.callbacks.callbacks,
            name in ad.sched.schedule,
            replacement.running,
        ) == (True, True, True)
        assert await apps.get_state(name) == "idle"
