Runtime activity sensors
========================

The core statistics collector publishes these entities in the ``admin``
namespace. Their states are process-local snapshots, not a persistent history.
The activity totals are integers and the activity rates are floating-point
occurrences per second. States are ``null`` until the first sample, or while
collection is disabled.

.. list-table::
   :header-rows: 1

   * - Total entity
     - Rate entity
     - Occurrence
   * - ``sensor.activity_state_changes_total``
     - ``sensor.activity_state_changes_per_second``
     - An existing entity's state value changes.
   * - ``sensor.activity_state_updates_total``
     - ``sensor.activity_state_updates_per_second``
     - An existing entity's state value or attributes change.
   * - ``sensor.activity_events_total``
     - ``sensor.activity_events_per_second``
     - An included non-state event is processed.
   * - ``sensor.activity_state_events_total``
     - ``sensor.activity_state_events_per_second``
     - An eligible ``state_changed`` event is processed.
   * - ``sensor.activity_service_calls_total``
     - ``sensor.activity_service_calls_per_second``
     - A registered service invocation is dispatched.
   * - ``sensor.activity_callback_dispatches_total``
     - ``sensor.activity_callback_dispatches_per_second``
     - A non-silent callback is dispatched.
   * - ``sensor.activity_callback_completions_total``
     - ``sensor.activity_callback_completions_per_second``
     - A non-silent callback reaches completion bookkeeping.

The existing ``sensor.callbacks_total_fired`` and
``sensor.callbacks_total_executed`` retain their original immediate-update
semantics; the standardized callback totals use the same non-silent
occurrences but are published at sampling cadence. Existing
``sensor.callbacks_average_fired`` and ``sensor.callbacks_average_executed``
are unchanged and do not use the standardized window below. Neither a service
dispatch nor a callback completion establishes successful execution.

The existing ``sensor.threads_current_busy`` counts concurrent non-silent
callback executions, including async callbacks; it is not a count of distinct
operating-system threads. ``sensor.threads_max_busy`` retains the peak of that
gauge. These gauges continue updating when periodic statistics are disabled.

Scope
-----

* State measurements include non-``admin`` namespaces, including plugin
  namespaces. A state update requires a change in the state value or
  attributes; identical writes and changes only to timestamps or other
  metadata do not count. Values and attributes are compared with Python
  equality. A state-value change also counts as one update.
* Entity creation and removal are excluded, including creation through
  ``set_state`` and plugin removal events. Namespace replacement and bulk
  refreshes are excluded; they are not expanded into per-entity activity.
  Subsequent individual plugin state events are included. Local notification
  replays are not counted again, and an equivalent plugin echo does not
  represent another semantic change.
* Non-state events include plugin and application events outside ``admin``,
  including ``call_service`` events. ``state_changed``, ``__AD_``-prefixed
  events, and the bookkeeping event types ``appd_started``, ``appd_stopped``,
  ``plugin_started``, ``plugin_stopped``, ``service_registered`` and
  ``service_deregistered`` are excluded. All events and state writes in
  ``admin`` are excluded, including application-originated ones. This avoids
  counting operational sensor updates and their bookkeeping.
* State events count valid ``state_changed`` events in all namespaces after
  event callbacks, once per event independently of HTTP,
  connected subscribers and their authorization. Events require an entity ID,
  an old state and a non-null new state different from it, using the
  same whole-payload equality as stream suppression. They include creation and
  metadata-only changes, but exclude removals, malformed events and unchanged
  payloads. Core runtime activity and threading instrumentation publications,
  and the core uptime sensor publication, are excluded to avoid self-generated
  activity. Other admin namespace events are included. This is an event rate,
  not a count of per-client deliveries, and can differ from state-update and
  state-change rates.
* Service calls include internal, application and authorized external calls in
  every namespace, including ``admin``. Calls are counted after a registered
  service is resolved and prepared for dispatch; unknown services and denied
  authorization are excluded. Nested calls count separately. Plugin traffic
  not routed through AppDaemon's service registry is not a service call here.
* Callback totals and rates follow the existing callback total accounting. Silent
  (``__silent``) callbacks are excluded. A dispatch can be discarded before
  execution, and a completion can follow an exception.
* Stream subscriptions, notifications and deliveries are not measurements of
  activity and do not multiply counts. An application callback actually
  dispatched in response to an admin sensor publication is still a callback
  occurrence under the legacy callback accounting semantics.

Sampling and metadata
---------------------

Activity is accumulated in 101 fixed 100 ms monotonic-time buckets. Bucket
counts are added to retained cumulative totals when their slots are reused,
and snapshots include all currently retained buckets. At each
sample, counts in the ten-second window are divided by actual observed
monotonic elapsed seconds, capped at ten seconds. The oldest included bucket
can include events up to 100 ms before the exact boundary. Delayed samples
discard expired buckets; inactivity eventually produces a valid zero.
Sampling and bucket time use real monotonic time even when the AppDaemon
scheduler uses simulated time. Buckets and totals reset on process restart.

Each new entity has ``definition``, ``scope``, ``unit_of_measurement``,
``target_window_seconds``, ``window_seconds``, ``sampling_interval_seconds``,
``last_sampled``, ``collection_status`` and ``partial_window`` attributes.
``last_sampled`` is a UTC wall-clock ISO timestamp, not scheduler time.
Before a sample, ``window_seconds``, ``last_sampled`` and ``partial_window``
are null. A zero-duration sample has a null rate. A window shorter than ten
seconds is partial and its rate is calculated over the elapsed portion.

``collection_status`` is ``initializing``, ``disabled``, ``warming_up``,
``collecting``, ``degraded`` or ``unavailable``. Degraded indicates a state
comparison failed and some measurements may be missing; the error is logged.
Unavailable indicates that the collector failed; its previously published
values are stale. Consumers should check status and freshness before using a
value. Disabled collection does not count new activity; standardized totals
and rates remain null with status ``disabled``. Legacy callback totals and
other pre-existing gauges continue their existing behavior. Enabling
collection requires a restart: standardized totals then start at zero and
do not include activity from the disabled process.

Collection uses the core ``admin_delay`` and ``stats_update`` settings and
legacy disable compatibility described in :doc:`CONFIGURE`. There is only
one periodic collector. Restart AppDaemon after changing statistics settings.

Ordered stream access
---------------------

An authorized managed WebSocket client with ``state.read`` can request
``listen_state_feed`` with an empty data object. Read these entities from the
``admin`` namespace in the returned snapshot, then apply subsequent
``state_feed_update`` messages in revision order. No REST endpoint or stream
protocol extension is required. HTTP must independently be enabled.

Performance benchmark
---------------------

Run the isolated benchmark from the repository root using the project's
installed dependencies::

   PYTHONPATH=. .venv/bin/python scripts/benchmark_runtime_activity.py --profile

The script creates temporary AppDaemon instances and does not read production
configuration. Defaults are five rounds of 5,000 operations for each minimal
workload, 500 event-and-callback operations per round, 100 publication passes
per round, and three seconds per mixed workload. Use ``--iterations``,
``--rounds``, ``--callback-iterations``, ``--publications`` and
``--mixed-seconds`` to change them; the mixed workload must run at least
1.1 seconds to exercise periodic publication.

The output reports median microseconds per operation across rounds (except the
single timed mixed run), operations per second, enabled-versus-disabled
percentage, mixed cycle counts and collector passes, publication time and
shallow aggregation storage. ``--profile`` additionally
prints cProfile function timings and standalone clock, lock, increment and
event-classification microbenchmarks, plus incremental traced memory for ten
times ``--iterations`` minimal events. Traced memory is not the total size of
pre-existing objects. cProfile and component timings are diagnostic and are not
additive.

The minimal event workload calls ``process_event`` with a reusable non-state
event in a headless, apps-disabled instance. It includes event classification,
disabled-debug logging checks and scheduler/mode checks; it excludes callback
dispatch, plugins, simulated-time scheduler kicks, HTTP, stream serialization
and network delivery. State and attribute timings include mutation and
enqueueing local notifications, but drain those notifications outside the
timed loop. The service workload invokes a registered no-op async service.
The event-and-callback workload includes a real async callback through
completion bookkeeping. These isolated workloads stop periodic collection to
avoid mixing its cost into hot-path measurements.

The mixed cycle performs a value change, attribute change, event with async
callback through completion, and service call. The enabled run retains the
one-second collector and verifies activity deltas and publication passes;
the disabled run has no statistics collector. Publication is measured both
for ``publish`` itself and with queued local event processing drained; neither
includes connected clients or the legacy callback-average and queue sampler.
All runs suppress logging and use the same fixed disabled-then-enabled order.
The benchmark is synthetic: host load, interpreter, scheduling, clients,
plugin behavior and actual application callbacks can materially change
results. Percentages can be large for very short operations.

For regression comparisons, run the same command on both revisions under
similar idle host conditions, repeat it, and compare absolute as well as
relative timings and profiles. Do not treat small differences or negative
overhead as a speedup without further measurements.
