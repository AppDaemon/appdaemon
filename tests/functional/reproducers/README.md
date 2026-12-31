# REL-13 lifecycle race regression

From the AppDaemon repository root, using the project's test environment:

```sh
python -m pytest -q tests/functional/reproducers/reproduce_app_generation_race.py
```

The preserved reproducer uses the isolated `configured_appdaemon` fixture, not
a live installation, and now passes. The permanent regression is also included
in `tests/functional/test_app_lifecycle_generations.py`; it verifies that a
retiring generation cannot remove replacement registrations or state.

Existing focused tests for nested lifecycle operations and cancellation are:

```sh
python -m pytest -q \
  tests/functional/test_app_services.py::test_manual_start_hook_can_wait_for_another_app_initialized \
  tests/functional/test_app_services.py::test_stop_cancels_start_waiting_for_scanner_lock
```

## REL-13B runtime retirement regressions

Run the test-only, subprocess-isolated experiment with an outer timeout:

```sh
timeout --kill-after=5s 180s python -m pytest -q \
  tests/functional/test_runtime_reload_poc.py \
  -o faulthandler_timeout=90
```

The controlled case constructs four real AppDaemon runtimes in one process,
reuses one loop and isolated HTTP endpoint, and checks dependency ordering,
generation rejection, managed WebSocket closure and representative persistence.
Stage 2 now uses production retirement of logging, import paths, runtime contexts
and background work. There is no test-only runtime binding cleanup. This is still
a controlled experiment, not a production supervisor.

Corrective cases require detached bindings, rejection of late extension tasks and
lifecycle starts, and responsive unsafe outcomes for held storage leases and
uncooperative executor work. Unsafe retirement retains database ownership and
prohibits replacement. Ordinary fixture teardown releases deliberately held work
only after measuring that unsafe result; it does not turn that result into success.
Invalid saved configuration is rejected before destructive shutdown.

The original Stage 1 diagnostic report and measurements are retained separately.
Storage closes new admission immediately, allows admitted transactions to finish
or roll back for three seconds, and refuses successful disposal while leases or
connections remain. Closed or retiring extension contexts cannot create tasks or
registrations. Synchronous cleanup callbacks must not block the event loop;
asynchronous user code must yield. No timer can preempt arbitrary Python code.

## REL-13B production supervisor

The normal `ADMain.run()` path now starts through `RuntimeSupervisor`. Internal
Python callers can request a reload with `request_reload(expected_runtime=ad)`;
process-owned callers await `wait(operation)`. Runtime-owned callbacks must hand
off the request without awaiting their own destruction. Existing application
reload signals are unchanged; no process restart operation is added.

Run the production-path experiments and coordinator regressions:

```sh
timeout --kill-after=5s 180s python -m pytest -q \
  tests/functional/test_runtime_supervisor.py \
  tests/unit/test_runtime_supervisor.py \
  tests/unit/test_yaml_config.py \
  -o faulthandler_timeout=90
```

These tests use the actual entrypoint supervisor for three consecutive reloads,
real configuration changes, listener rebinding, authenticated stream reconnects,
dependency ordering and persistence. Retirement failures prohibit replacement;
replacement initialization permits at most one safely gated known-good recovery.
Saved configuration is never rewritten by recovery. Configuration source bytes,
including consumed includes and secrets, are captured for preflight; initialization
uses a deep copy of the validated model. Later source changes are reported rather
than silently reread. Application source/config scanning remains runtime-owned.
Changes to process-owned logging configuration or event-loop selection are rejected.

The current transition and 64 recent records belong to the process supervisor.
The normal entrypoint also owns a private, bounded SQLite operation journal at
`.storage/runtime-operations.db`, independent of runtime storage leases. It uses
the existing exclusive database-ownership mechanism, restrictive permissions and
transactional commits before destructive phases. Journal failure disables public
reload admission: acceptance requires a durable commit and completion cannot
claim success without one.
Pending/running records found after process interruption become `unknown` and
are never replayed. Historical terminal outcomes remain historical.

Managed interactive administrators negotiate `admin_runtime_reload_v1` in stream
hello, together with process UUID, runtime generation and PID. Submit
`admin_runtime_reload` with the client-chosen 32-hex `operation_id`, `generation`
and `process_id`; keep the ID before sending. A durable acceptance response is
attempted before process-owned execution begins. This acknowledgement does not
promise successful reload. Identical IDs/owners/payloads return the existing
operation, while different concurrent IDs or stale identities are rejected.
`admin_runtime_reload_status` takes `operation_id`; current administrator
authorization and operation-owner isolation apply to retrieval too.

After authenticated reconnection, reconcile the saved ID rather than resending
reload or inferring success from connectivity. Results distinguish rejection,
safe recovery, unsafe retirement, initialization failure, cancellation, success
and unknown outcomes. An unsafe or terminally failed runtime may have no remaining
HTTP listener: the protected process journal remains authoritative, and the
client must report unavailable reconciliation until operator recovery, not guess
an outcome. No second coordinator or diagnostic server is introduced.

Run the API-path cases with a bounded process:

```sh
timeout --kill-after=5s 180s python -m pytest -q \
  tests/functional/test_runtime_supervisor.py -k real_management_api \
  -o faulthandler_timeout=90
```

These add real management API reload cycles, lost-acknowledgement reconciliation,
duplicate/concurrent/stale requests, unauthenticated and nonadministrator denials,
revoked sessions, preflight rejection, recovery and unsafe resources. SIGINT and
SIGTERM take precedence over replacement. No code forcibly terminates arbitrary
threads or loop-blocking work.

The same-generation termination comparison executes the exact baseline method
from commit `689d136fa9e76f51587ae9c57629a33f8d14c3b6`: retaining a manually
stopped object previously invoked its successful terminate hook again on global
shutdown. A per-object completion guard now skips that duplicate while preserving
cleanup retries and resetting before a supported subsequent initialization.
