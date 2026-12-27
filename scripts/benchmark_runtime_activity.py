#!/usr/bin/env python3
"""Reproducible, isolated runtime activity microbenchmarks."""

import argparse
import asyncio
import cProfile
import io
import logging
import pstats
import statistics
import sys
import tempfile
import threading
import time
import timeit
import tracemalloc
from contextlib import asynccontextmanager
from pathlib import Path

from appdaemon.appdaemon import AppDaemon
from appdaemon.dependency_manager import DependencyManager
from appdaemon.logging import Logging
from appdaemon.models.config.appdaemon import AppDaemonConfig

EVENT = {"event_type": "benchmark_event", "data": {}}
TRIGGER = {"event_type": "benchmark_trigger", "data": {}}


@asynccontextmanager
async def instance(root, enabled, apps):
    root.mkdir()
    app_dir = root / "apps"
    app_dir.mkdir()
    if apps:
        (app_dir / "activity_benchmark_app.py").write_text(
            "from appdaemon.adapi import ADAPI\n"
            "class BenchmarkApp(ADAPI):\n"
            "    async def initialize(self):\n"
            "        await self.listen_event(self.callback, 'benchmark_trigger')\n"
            "    async def callback(self, event_name, event_data, **kwargs):\n"
            "        pass\n",
            encoding="utf-8",
        )
        (app_dir / "apps.yaml").write_text(
            "benchmark_app:\n  module: activity_benchmark_app\n  class: BenchmarkApp\n",
            encoding="utf-8",
        )
        sys.path.insert(0, str(app_dir))
    config = AppDaemonConfig.model_validate({
        "config_dir": root,
        "config_file": root / "appdaemon.yaml",
        "app_dir": app_dir,
        "latitude": 40.7,
        "longitude": -74.0,
        "elevation": 0,
        "time_zone": "America/New_York",
        "disable_apps": not apps,
        "stats_update": "realtime" if enabled else "none",
        "admin_delay": 1,
    })
    ad = AppDaemon(Logging(), asyncio.get_running_loop(), config)
    if apps:
        ad.app_management.dependency_manager = DependencyManager(python_files=[], config_files=[])
    await ad.initialize()
    ad.start()
    try:
        async with asyncio.timeout(15):
            while not ad.utility.startup_complete:
                await asyncio.sleep(0.01)
            if apps:
                await ad.utility.app_update_event.wait()
                while ad.app_management.get_app("benchmark_app") is None:
                    await asyncio.sleep(0.01)
        yield ad
    finally:
        await ad.stop()
        if apps:
            sys.path.remove(str(app_dir))
            sys.modules.pop("activity_benchmark_app", None)


async def wait_completion(ad, target):
    async with asyncio.timeout(15):
        while ad.state.state["admin"]["sensor.callbacks_total_executed"]["state"] < target:
            await asyncio.sleep(0)


async def timed(action, iterations, rounds, drain=False):
    samples = []
    for _ in range(rounds):
        start = time.perf_counter()
        for i in range(iterations):
            await action(i)
        samples.append((time.perf_counter() - start) / iterations)
        if drain:
            await asyncio.sleep(0)
    return statistics.median(samples)


def report(name, disabled, enabled):
    print(f"{name:24s} off={disabled * 1e6:9.3f} us/op {1 / disabled:10.0f} op/s "
          f"on={enabled * 1e6:9.3f} us/op {1 / enabled:10.0f} op/s "
          f"overhead={(enabled / disabled - 1) * 100:+7.1f}%")


def profile_components():
    lock = threading.Lock()
    bucket = [0] * 6
    totals = [0] * 6
    event = "benchmark_event"
    excluded = {"state_changed", "appd_started", "appd_stopped", "plugin_started",
                "plugin_stopped", "service_registered", "service_deregistered"}
    context = {"lock": lock, "bucket": bucket, "totals": totals, "event": event,
               "excluded": excluded, "clock": time.monotonic_ns}
    components = {
        "clock": "clock()",
        "lock pair": "with lock: pass",
        "bucket increment": "bucket[2] += 1",
        "bucket + total increments": "bucket[2] += 1; totals[2] += 1",
        "classification": "isinstance(event, str) and event not in excluded and not event.startswith('__AD_')",
    }
    print("Component microbenchmarks (median ns/op, standalone, not additive):")
    for name, statement in components.items():
        samples = timeit.repeat(statement, globals=context, number=200_000, repeat=5)
        print(f"  {name}: {statistics.median(samples) * 1e9 / 200_000:.1f}")


async def main(args):
    logging.disable(logging.CRITICAL)
    if args.profile:
        profile_components()
    measurements = {}
    with tempfile.TemporaryDirectory(prefix="appdaemon-activity-bench-") as directory:
        root = Path(directory)
        for enabled in (False, True):
            mode = "on" if enabled else "off"
            measurements[mode] = {}
            async with instance(root / f"headless-{mode}", enabled, False) as ad:
                await ad.admin_loop.stop()
                await ad.state.add_entity("default", "sensor.bench", "initial", {"n": -1})

                async def state(i):
                    await ad.state.set_state("benchmark", "default", "sensor.bench", state=str(i))

                async def attribute(i):
                    await ad.state.set_state("benchmark", "default", "sensor.bench", attributes={"n": i})

                async def event(i):
                    await ad.events.process_event("default", EVENT)

                async def service_callback(namespace, domain, name, data):
                    return None

                ad.services.register_service("default", "benchmark", "call", service_callback, silent=True)

                async def service(i):
                    await ad.services.call_service("default", "benchmark", "call")

                for name, action, drain in (("state value", state, True), ("state attribute", attribute, True),
                                            ("minimal event", event, False), ("service", service, False)):
                    measurements[mode][name] = await timed(action, args.iterations, args.rounds, drain)
                if args.profile:
                    profiler = cProfile.Profile()
                    profiler.enable()
                    for i in range(args.iterations):
                        await event(i)
                    profiler.disable()
                    output = io.StringIO()
                    pstats.Stats(profiler, stream=output).strip_dirs().sort_stats("tottime").print_stats(15)
                    print(f"\nProfile minimal event ({mode}; {args.iterations} operations):\n{output.getvalue()}")
                    if enabled:
                        tracemalloc.start()
                        for i in range(args.iterations * 10):
                            await event(i)
                        current, peak = tracemalloc.get_traced_memory()
                        tracemalloc.stop()
                        print(f"Traced incremental allocations for {args.iterations * 10} events: "
                              f"current={current} bytes, peak={peak} bytes")

                if enabled:
                    measurements[mode]["publication"] = await timed(
                        lambda i: ad.activity.publish(), args.publications, args.rounds, True
                    )
                    async def publish_and_drain(i):
                        await ad.activity.publish()
                        await asyncio.sleep(0)

                    measurements[mode]["publication with replay"] = await timed(
                        publish_and_drain, args.publications, args.rounds
                    )
                    activity = ad.activity
                    size = (sys.getsizeof(activity.bucket_ids) + sys.getsizeof(activity.buckets)
                            + sum(sys.getsizeof(bucket) for bucket in activity.buckets)
                            + sys.getsizeof(activity.expired_totals))
                    print(f"Aggregation storage: {len(activity.buckets)} buckets, "
                          f"{sum(map(len, activity.buckets))} counter slots, {size} shallow structural bytes")

            async with instance(root / f"apps-{mode}", enabled, True) as ad:
                await ad.state.add_entity("default", "sensor.bench", "initial", {"n": -1})

                async def callback_event(i):
                    target = ad.state.state["admin"]["sensor.callbacks_total_executed"]["state"] + 1
                    await ad.events.process_event("default", TRIGGER)
                    await wait_completion(ad, target)

                # The microbenchmark excludes periodic sampling; mixed workload below includes it.
                await ad.admin_loop.stop()
                measurements[mode]["event + callback"] = await timed(
                    callback_event, args.callback_iterations, args.rounds, True
                )

            async with instance(root / f"mixed-{mode}", enabled, True) as ad:
                await ad.state.add_entity("default", "sensor.mixed", "initial", {"n": -1})
                ad.services.register_service("default", "benchmark", "call", service_callback, silent=True)
                passes = 0
                original_publish = ad.activity.publish

                async def counted_publish():
                    nonlocal passes
                    passes += 1
                    await original_publish()

                ad.activity.publish = counted_publish
                before = ad.activity.snapshot()[0]
                count = 0
                start = time.perf_counter()
                while time.perf_counter() - start < args.mixed_seconds:
                    await ad.state.set_state("benchmark", "default", "sensor.mixed", state=str(count))
                    await ad.state.set_state("benchmark", "default", "sensor.mixed", attributes={"n": count})
                    target = ad.state.state["admin"]["sensor.callbacks_total_executed"]["state"] + 1
                    await ad.events.process_event("default", TRIGGER)
                    await ad.services.call_service("default", "benchmark", "call")
                    await wait_completion(ad, target)
                    count += 1
                elapsed = time.perf_counter() - start
                after = ad.activity.snapshot()[0]
                delta = [end - start_value for start_value, end in zip(before, after)]
                measurements[mode]["mixed cycle"] = elapsed / count
                if enabled:
                    expected = [count, count * 2, count, count, count, count]
                    if delta != expected or passes == 0:
                        raise RuntimeError(f"Mixed workload accounting failed: {delta=}, {expected=}, {passes=}")
                print(f"Mixed {mode}: {count} cycles in {elapsed:.3f}s, {passes} publication passes; "
                      f"activity deltas {delta}")
        print("\nTimings (median of rounds except mixed cycle; lower is better):")
        for name in ("minimal event", "state value", "state attribute", "service", "event + callback", "mixed cycle"):
            report(name, measurements["off"][name], measurements["on"][name])
        print(f"Activity publication: {measurements['on']['publication'] * 1000:.3f} ms/pass")
        print(f"Publication with queued event processing: "
              f"{measurements['on']['publication with replay'] * 1000:.3f} ms/pass")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=5000)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--callback-iterations", type=int, default=500)
    parser.add_argument("--mixed-seconds", type=float, default=3)
    parser.add_argument("--publications", type=int, default=100)
    parser.add_argument("--profile", action="store_true")
    options = parser.parse_args()
    if min(options.iterations, options.rounds, options.callback_iterations, options.publications) <= 0 or options.mixed_seconds < 1.1:
        parser.error("counts must be positive and --mixed-seconds must be at least 1.1")
    asyncio.run(main(options))
