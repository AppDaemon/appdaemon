*************
Configuration
*************

When you have AppDaemon installed using either Docker or ``pip``, you are ready to
start working on the ``appdaemon`` configuration file, its main configuration file.

Appdaemon Configuration File Format
===================================

The AppDaemon configuration file is usually a ``YAML`` file. Since AppDaemon 4.3.0,
the main and app configuration files can also use ``TOML``. Existing TOML
installations remain supported, and YAML and TOML can be mixed. TOML
configuration is not available for HADashboard. Secrets files must use the
extension expected by the configuration file that references them.

YAML is preferred when both formats define the same file. For app configuration,
``.yaml`` and ``.yml`` are supported; a YAML file shadows the same-stem TOML
file as a whole, rather than merging with it. Having both ``.yaml`` and ``.yml``
for one app stem is an error. App definitions with the same name in different
selected files are also an error. During a live file update, AppDaemon keeps the
last valid active configuration until the conflict is corrected. The reserved
``global_modules`` section combines entries as a set. ``sequence`` definitions
combine by name in sorted file-path order; if a name is defined more than once,
the definition in the last file in that order is used.

For automatic main-configuration discovery, AppDaemon checks locations in their
existing order (``~/.homeassistant``, ``/etc/appdaemon``, then ``/conf``) and
checks ``appdaemon.yaml`` before ``appdaemon.toml`` within each location.
Therefore an earlier location's TOML file takes precedence over YAML in a later
location. ``--configfile`` continues to select exactly the requested file.
Selecting YAML does not fall back to TOML if the YAML file cannot be parsed.
If both ``appdaemon.yaml`` and ``appdaemon.toml`` exist in the selected
directory, the YAML file is used and the TOML file is shadowed.
Offline ``adctl`` configuration reads use the same YAML-before-TOML order.

A useful online resource for converting from YAML to TOML and back can be found at `transform tools <https://transform.tools/yaml-to-toml>`_.

Configuring AppDaemon
=====================

If you are using Docker, you should already have a skeleton configuration generated the first-time the container is run, under the bind-mounted configuration directory.
For ``pip`` users, create a configuration directory somewhere where all the AppDaemon data will be stored (e.g., ``/home/homeassistant/conf``) and create a file in there called ``appdaemon.yaml``.

The top level configuration is divided in various sub-sections:

:ref:`appdaemon`
  Main configuration options for AppDaemon.
:ref:`logs` (optional)
  Configure logging-related options.
:ref:`secrets` (optional)
  Define a custom secret file to store sensitive information separately from the main configuration file.
:ref:`storage` (optional)
  Configure AppDaemon's database-backed core storage.

App count sensor
----------------

When apps are enabled, ``admin`` namespace entity ``sensor.total_apps`` reports
the number of configured apps, including disabled, stopped and failed apps.
Global modules and sequences are excluded. The count is initialized from the
loaded configuration and updated when configuration files are processed or an
in-memory app is created. Previously the sensor remained at its initial zero.
This count need not equal the sum of ``sensor.active_apps`` and
``sensor.inactive_apps``, which track lifecycle transitions.

Runtime statistics
------------------

AppDaemon collects callback averages and worker-thread queue attributes in
the ``admin`` namespace whether or not a legacy admin interface, HTTP,
dashboards, or apps are enabled. Collection starts after the scheduler is
started and stops with AppDaemon. The existing ``admin_delay`` setting under
``appdaemon`` controls the delay between collection passes (one second by
default); the delay begins after the previous pass completes. The collector
does not enable HTTP; stream access still requires HTTP to be enabled through
an existing HTTP consumer.

Set ``appdaemon.stats_update: none`` to disable this periodic collection.
The default is ``realtime``. The legacy ``admin.stats_update: none`` and
``old_admin.stats_update: none`` settings also disable it. When both legacy
sections are configured, ``old_admin.stats_update`` takes precedence over
``admin.stats_update``, as before, including its default of ``realtime``.
These legacy settings are honored even when HTTP is disabled. The core
``appdaemon.stats_update: none`` always disables collection.
Restart AppDaemon after changing these settings.

Disabling periodic collection does not remove sensors or disable other
instrumentation: callback totals and busy gauges still update on callback
activity, and uptime and plugin performance retain their utility-loop
schedule. Callback average sensors remain at their initialized values when
no sample has been collected. Their existing averaging algorithm is unchanged:
it retains up to ten samples and divides their sum by elapsed scheduler time
between the first and last samples. Consequently it is not necessarily a
ten-second rolling average, especially during startup or simulated time.
The new activity counters, rates, scope and metadata are documented in
:doc:`RUNTIME_ACTIVITY`.

Minimal example
===============

A minimal ``appdaemon.yaml`` file should look something like this.
The ``plugins`` section configures the communication with Home Assistant.

.. code:: yaml

    # appdaemon.yaml
    appdaemon:
      time_zone: CET
      latitude: 51.725
      longitude: 14.3434
      elevation: 0
      plugins:
        HASS:
          type: hass
          ha_url: <home_assistant_base_url>
          token: <some_long_lived_access_token>

The same configuration in a TOML file would be called ``appdaemon.toml`` and would look like this:

.. code:: toml

  [appdaemon]
  time_zone = "CET"
  latitude = 51.725
  longitude = 14.3434
  elevation = 0

  [appdaemon.plugins.HASS]
  type = "hass"
  ha_url = "<home_assistant_base_url>"
  token = "<some_long_lived_access_token>"

Both YAML and TOML files work in similar ways to express atomic values, lists and dictionaries, from this point on, some examples will be given in both formats, but the end-user
is encouraged to learn the ins and outs of both formats to help in converting configurations from one format to another.

Plugins
-------

In the example above, you will see the inclusion of a plugin called ``HASS``.
This is used to configure the communication with a Home Assistant instance.
For most applications there is little significance to this - just configure a single plugin for HASS exactly as above. However, for power users, this is a way to allow AppDaemon to work with more than one installation of Home Assistant and/or other plugins such as MQTT.

The plugin architecture also allows the creation of plugins for other purposes, e.g.,
different home automation systems.

To configure more than one plugin, simply add a new section to the ``plugins`` section and configure it appropriately. See the :ref:`plugins <plugins>` section for more details.

Before you do this, make sure to review the section on namespaces to fully understand what this entails, and if you are using more than one plugin, make sure you use the namespace directive to create a unique namespace for each plugin.
(One of the plugins may be safely allowed to use the default value, however, any more than that will require the namespace directive. There is also no harm in giving them all namespaces, since the default namespace is literally ``default``
and has no particular significance, it's just a different name, but if you use namespaces other than default you will need to change your Apps to understand which namespaces are in use.).

.. _storage:

storage
========

AppDaemon 5 includes database-backed core storage for future authentication, managed configuration,
audit and extension-managed persistence features. Existing YAML and TOML configuration remains in use.
No storage configuration is required. By default, AppDaemon creates ``<config_dir>/.storage/appdaemon.db``
and uses SQLAlchemy with the ``aiosqlite`` SQLite driver.

An optional top-level ``storage`` section can override the database URL:

.. code:: yaml

    storage:
      url: sqlite+aiosqlite:///appdaemon.db

Relative SQLite paths are resolved under ``<config_dir>/.storage``. Absolute paths are supported.
AppDaemon currently supports SQLite only; PostgreSQL and other engines are not enabled.
Database parameter values are hidden from SQLAlchemy engine logs. DEBUG records
from the ``aiosqlite`` and ``sqlalchemy.engine.Engine`` loggers are suppressed
process-wide because database driver diagnostics can otherwise expose credential
hashes; higher-severity records remain enabled.
SQLite paths containing ``?`` or ``%`` and databases with multiple hard links are not supported.
Database URLs may use AppDaemon's secret-handling conventions, but credentials must not be written to
logs or source-controlled configuration.

AppDaemon holds an exclusive operating-system lock associated with the resolved database path from
before migrations until storage shutdown. Another AppDaemon instance or an offline authentication
write using the same path cannot run concurrently, even from a different configuration directory.
Lock files must not be removed while in use. Filesystems must provide reliable cross-process advisory
locks. Direct SQLite writers and older AppDaemon versions do not participate in this coordination.

AppDaemon automatically applies Alembic migrations during startup. Before migrating an existing SQLite
database, it creates a consistent backup under ``<config_dir>/.storage/backups`` using SQLite's backup
API. Backups and the database may contain sensitive managed data and should have restricted permissions.

To move or restore an AppDaemon instance, shut it down completely and copy the entire configuration
directory, including hidden ``.storage`` files. The instance can then be started from the copied location
without a database export/import operation. Copying the configuration directory from a running instance
is not transactionally consistent; stop AppDaemon first. Explicit external databases, external files and
absolute deployment paths require separate migration arrangements.

``.storage`` is normally unsuitable for source control and is included in complete configuration backups.

Authentication foundation
=========================

AppDaemon 5 provides database-backed users, capabilities, capability
groups, access tokens, interactive sessions, password hashing and audit events.
Legacy authentication remains the default. Managed authentication and
server-side authorization are available when explicitly configured.
Existing legacy anonymous and shared-password behavior remains unchanged.
Online user and capability group administration uses the managed Stream API
and requires an interactive administrator session. ``auth.manage`` on a
scoped token does not grant administrator access. See :doc:`REST_STREAM_API`
and :doc:`ADCTL` for operations and authentication.

Legacy HTTP and stream authentication is validated by ``AuthManager`` using
the existing ``http.password`` setting and bcrypt browser cookies. Passwordless
clients have the synthetic principal ``legacy.anonymous``; authenticated
legacy clients have ``legacy.authenticated``. These principals are not managed
users and have no managed administrator privileges. HTTP requests expose their
context through ``appdaemon.http.AUTH_CONTEXT_KEY``; stream connections retain
their context internally. The manager's ``login(username, password)`` verifies
a managed password and issues a session together. Managed endpoints accept
sessions and scoped access tokens when managed mode is selected.

Stream cookie verification now requires the configured browser-cookie bcrypt
work factor, matching HTTP. Cookies created with another work factor are
rejected before verification; sign in again to obtain a compatible cookie.

Browser and stream authentication attempts and failed legacy API credentials
produce audit events. Audit records use the main log by default; an explicit
``audit`` destination can be configured under the top-level ``logs``
section:

.. code:: yaml

    logs:
      audit:
        filename: /path/to/logs/audit.log

The parent directory must exist and be writable by AppDaemon. If using the
previous ``audit_log`` configuration, rename it to ``audit``; ``audit_log``
no longer selects the audit destination. HTTP access logs omit query strings
and request headers to avoid recording credentials supplied in URLs or referrers.

The default authentication configuration is:

.. code:: yaml

    auth:
      mode: legacy
      allow_legacy_password: false
      password_policy:
        enabled: true
        min_length: 15
        max_length: 128
        reject_common_passwords: true
      session_idle_timeout: 1800
      session_max_lifetime: 86400
      session_retention: 604800

Set ``session_idle_timeout`` or ``session_max_lifetime`` to ``0`` to disable
that timeout. Negative values are invalid. A password is never stored in
plaintext; managed passwords use independently salted Argon2id hashes.
Password policy is independent of credential safety, and an authorized
administrator may use ``--force`` for an individual password operation.

``session_retention`` is a non-negative integer number of seconds (default
604800, seven days). Expired sessions are retained until that interval after
the earlier of their absolute and idle expiration; revoked sessions are retained
until that interval after revocation. Zero makes inactive sessions immediately
eligible. Expiration and revocation invalidate credentials immediately, not
when records are removed. Non-expiring active sessions are never removed.
Housekeeping runs once after storage migrations and authentication initialization,
then approximately hourly; failures are logged and do not stop AppDaemon.
Authentication audit events are written to logs independently and are not pruned,
and access tokens are not deleted by this policy. The database migration adds
session deadline indexes; take the usual backup before upgrading.

Core maintenance operations register an async callable returning a removal count
with ``Housekeeping`` during AppDaemon initialization. Operations run serially,
fail independently, and are cancelled before storage shutdown. Future retention
operations should use transactional storage access and must not log secrets.

To activate managed authentication, stop AppDaemon, bootstrap an administrator,
validate the database, and explicitly configure ``auth.mode: managed`` before
starting. See :doc:`ADCTL` for commands and offline password recovery.

Runtime authorization
---------------------

The managed handlers use an immutable, in-memory authorization
snapshot owned by ``AuthManager``. SQLite remains the durable source of users,
memberships, capabilities, tokens and sessions; the snapshot contains identity,
effective group permissions, credential IDs and expiry information, but no
passwords, raw tokens or raw session credentials. Token permissions are the
intersection of assigned capabilities and the owner's current effective
capabilities, including those provided by the built-in Administrators group.
Tokens never acquire administrator status or interactive-only management
access. Interactive administrator sessions retain unrestricted access.

Existing tokens need no migration or recreation. After upgrading, an
administrator-owned token may gain effectiveness for capabilities already
assigned to it that were previously masked by the exclusion of the built-in
group. Review and remove unwanted token assignments before upgrading.

The snapshot is loaded at initialization and replaced after each managed
security mutation. Mutations are serialized and managed authorization is
temporarily unavailable while a transaction and its snapshot reload run. This
also covers the interval after commit and before publication. After a failed
transaction the manager attempts to reload from storage. Cancellation or an
unsuccessful reload schedules one additional recovery after transaction
cleanup, serialized with other security mutations. Recovery always reads
committed storage rather than restoring an old snapshot. If it fails, managed
authorization stays unavailable and managed connections are closed; operators
must restore storage and reload the runtime state before accepting new sessions.
The manager does not continuously probe storage: an outage is detected when
an operation next requires database access.
Committed snapshots are compared for changed users, tokens and sessions; the
managed stream indexes connections by user and credential IDs and rechecks only
affected connections. Effective permission changes close those connections,
including on grants, while changes that do not alter a credential's effective
authorization do not. Reconnection is required. The capability snapshot on a
context is advisory; current policy decisions remain authoritative.

Expiration is checked against the current clock in memory. Meaningful session
requests persist activity immediately in SQLite; this deliberately keeps one
write per such request rather than coalescing timestamps and changing restart
semantics. Activity is checked after waiting for the mutation lock and again
after a delayed database update, which is rolled back if the original deadline
has elapsed. Passive delivery does not update activity. Ordinary outbound
authorization does not query SQLite. Snapshot size and reload cost scale with
persisted users, memberships and unrevoked, unexpired credentials; reloads occur
on security mutations rather than on each event. A single stream deadline heap
schedules session idle and absolute expiry and token expiry without database
polling. Activity can move a session deadline; obsolete heap entries are bounded
and rechecked before closing a connection.

These guarantees apply to changes made through this manager in a single
AppDaemon process. Direct database changes do not invalidate its snapshot.
Cooperating AppDaemon instances and offline authentication writers are excluded
by database ownership locking. Managed WebSockets recheck
current authorization after acquiring their send lock; protected messages are
dropped if the snapshot is unavailable. Invalidated connections are marked
immediately, their subscriptions and queued deliveries are removed, and their
network closure is scheduled independently of mutations. Already committed
transport data cannot be recalled.

Managed HTTP authentication
---------------------------

Provisioning a user or setting ``allow_legacy_password`` does not enable managed
mode. When managed mode is selected, startup must acquire database
ownership, initialize storage and migrations, load authorization state and
verify an enabled interactive administrator before opening the HTTP listener.
Failures abort startup. Shutdown stops the HTTP listener and managed sockets
before disposing authentication and storage and releasing ownership. Legacy
mode remains the default and does not require managed accounts.

The managed same-origin interface is:

* ``GET /auth/login`` returns the managed username/password form.
* ``GET /api/appdaemon/auth/csrf`` returns ``{"csrf_token": "..."}`` and sets
  the matching ``ad_csrf`` cookie.
* ``POST /api/appdaemon/auth/login`` accepts JSON with ``username`` and
  ``password`` and returns ``{"authenticated": true}``, or accepts the browser
  form and redirects to ``/``. It sets an opaque ``ad_session`` cookie, not a
  credential in the response body. Invalid credentials produce a generic 401.
* ``POST /api/appdaemon/auth/logout`` revokes the session and clears its cookie.
  JSON clients receive ``{"authenticated": false}``; browser forms redirect to
  ``/auth/login``. Repeated logout is safe.
* ``GET /api/appdaemon/auth/me`` returns ``principal``, ``user_id``,
  ``username``, ``display_name``, ``auth_method``, ``is_administrator``, and
  the current credential's ``capabilities``. Legacy synthetic identities have
  no managed user ID. These capabilities are advisory; authentication alone
  never authorizes an operation.

The ``ad_session`` cookie is HttpOnly, SameSite=Strict and scoped to ``/``.
It is Secure for direct HTTPS or HTTPS reported by an explicitly trusted
proxy under the contract below. A positive
absolute timeout sets the cookie's maximum age; when disabled, the cookie is a
browser-session cookie. Server-side idle and absolute expiration and revocation
remain authoritative across restarts. Plain HTTP exposes credentials and
cookies to network observers: use HTTPS on untrusted networks.

Login and logout require a matching same-origin ``Origin`` (or ``Referer`` when
Origin is absent), plus the CSRF cookie and matching token. JSON requests send
the token in ``X-CSRF-Token``; forms send ``csrf_token``. Unsafe requests using
session or legacy cookies also require both checks. Bearer-only clients do not
need CSRF tokens, and the handlers do not enable CORS.

For managed requests, an explicitly supplied Authorization header is selected
first; it must contain a valid ``Bearer ad_at_...`` token. Otherwise an
``ad_session`` cookie is selected. An invalid selected credential never falls
back. Only explicitly enabled legacy compatibility may then use the existing
legacy cookie, header or query password, with the cookie retaining precedence.
Managed credentials are not accepted in query parameters. Neither compatibility
nor any managed credential grants unrestricted access to existing API routes.
In managed compatibility mode, legacy header and query passwords that look like
managed session or access-token credentials are rejected to prevent credential
confusion; legacy-only mode is unchanged.

Login admits at most 10 attempts per username and 30 per source in a rolling
60-second window, including successful attempts, with at most four concurrent
verifications and 4096 tracked keys. Excess attempts return 429 with
``Retry-After``. The bounded in-memory state resets on restart and uses the
socket peer, or the validated client address supplied by a trusted proxy.
Untrusted forwarding headers cannot select a source. Credential submissions are size-limited. Manager audit
events record logins, failures, session creation and revocation; HTTP protection
failures and rate limits are also audited without credential values.

Managed WebSocket authentication supports ``ad_session`` on the HTTP
upgrade and managed access tokens in the ``hello`` message. The browser sends
the HttpOnly cookie automatically; JavaScript must not read or retransmit it.
Session authentication requires a same-origin WebSocket ``Origin``. Token
clients need no Origin. SockJS and Socket.IO remain legacy-only. Stream and
HTTP authentication share the bounded rate limiter, with stream handshakes
counting toward its source and concurrency limits. An unknown peer address
can make several clients share a source limit.
Managed routing explicitly allows bundled login assets; user-defined static
directories and other unclassified routes require administrator authorization.
Existing bundled clients remain legacy clients. See :doc:`REST_STREAM_API` for
the protocol and authorization matrix.

Managed stream resource limits
------------------------------

Managed WebSockets default to at most 256 tracked connections, a 30-second
authentication deadline, and a 16 MiB maximum serialized outbound message.
These settings are configurable under ``http``:

.. code-block:: yaml

   http:
     url: http://127.0.0.1:5050
     managed_stream_max_connections: 256
     managed_stream_handshake_timeout: 30
     managed_stream_max_outbound_bytes: 16777216

Connections above the limit receive HTTP 503; an expired handshake or an
oversized outbound message closes the connection rather than silently dropping
an update. Limits apply only to managed WebSockets. The existing per-connection
limit of 128 pending event deliveries also closes slow consumers. Inbound
WebSocket frames use aiohttp's 4 MiB default, and the managed login body has
an 8 KiB limit.

These are not a strict total-memory bound: event payloads can already be large
before they are queued, and serialization allocates memory before the outbound
size check. Invalidation removes a tracked connection before transport cleanup
finishes. Deployments should apply appropriate upstream connection, traffic and
payload limits as well. Increasing the configured limits increases resource
exposure.

Trusted reverse proxies for managed authentication
--------------------------------------------------

Direct access requires no proxy configuration:
the actual connection supplies the client address, scheme and Host. Forwarded
headers from an untrusted peer are ignored. Direct deployments must restrict
access and validate DNS and Host routing at their network boundary.

For a single controlled reverse proxy, list only its immediate source IP or
network; IPv4 and IPv6 addresses and CIDRs are accepted. Nothing, including
localhost or private networks, is trusted by default:

.. code-block:: yaml

   http:
     url: http://127.0.0.1:5050
     trusted_proxies:
       - 127.0.0.1
       - 2001:db8:1234::10

Each request from a trusted peer **must** contain exactly one value for each
of these headers, with no comma-separated chains or whitespace:

* ``X-Forwarded-For``: the browser's IP address, without a port.
* ``X-Forwarded-Proto``: ``http`` or ``https``.
* ``X-Forwarded-Host``: the public DNS hostname, IPv4 address, or bracketed
  IPv6 address, optionally with its external port.
* ``X-Forwarded-Port``: the external port, including default ports 80 or 443.
  If the host includes a port, both values must agree.

The standardized ``Forwarded`` header, multiple hops, scoped IPv6 addresses,
and partially supplied forwarding information are unsupported and are
rejected for trusted peers. Malformed, duplicate, conflicting or missing
supported headers receive HTTP 400, not a direct-request fallback. The proxy
must overwrite all four headers on every request, remove ``Forwarded``, and
reject unexpected external Host values. It must not append a client-supplied
chain. Configure the external hostname and port from a controlled virtual host,
not an unsanitized incoming header. For example, an HTTPS virtual host for
``appdaemon.example.com`` can set the following nginx directives in its proxy
location, in addition to the deployment's normal WebSocket upgrade directives:

.. code-block:: nginx

   proxy_set_header X-Forwarded-For $remote_addr;
   proxy_set_header X-Forwarded-Proto https;
   proxy_set_header X-Forwarded-Host appdaemon.example.com;
   proxy_set_header X-Forwarded-Port 443;
   proxy_set_header Forwarded "";

Restrict the upstream listener so that untrusted clients cannot connect from
a trusted address, and trust only proxies under your control. Broad CIDRs are
dangerous because every host in the range can impersonate clients and origins.
The proxy must accept only the intended external host and prevent direct
access that bypasses these restrictions. Audit events use the validated client
address; HTTP access logs retain the immediate peer. Legacy mode does not
interpret these headers for managed authentication.

.. _appdaemon:

appdaemon
=========

The following options are available under the ``appdaemon`` section:

.. list-table::
  :widths:  10 70 10
  :header-rows: 1

  * - Name
    - Description
    - Required

  * - time_zone
    - Used by AppDaemon for its internal time-related operations (e.g. America/New_York).
    - **Yes**

  * - latitude
    - Used by AppDaemon for its internal location-related operations (decimal format).
    - **Yes**

  * - longitude
    - Used by AppDaemon for its internal location-related operations (decimal format).
    - **Yes**

  * - elevation
    - Meters above sea level. Used by AppDaemon for its internal location-related operations.
    - **Yes**

  * - plugins
    - Configure the plugins used by AppDaemon to communicate with third-party systems (e.f. Home Assistant, MQTT broker).

      See the :ref:`plugins` section for more details.
    - **Yes**

  * - filters
    - See the :ref:`filters` section for more details.
    - No

  * - app_dir
    - Load *AppDaemon apps* from a different directory than the default configuration directory.
    - No

  * - exclude_dirs
    - When loading *AppDaemon apps* in the ``apps`` directory, ignore these subdirectories.
      By default AppDaemon ignores all directories with a ``.`` in their name (hidden folders).

      Example:

      .. code:: yaml

        exclude_dirs:
          - dir1
          - dir2
          - dir3

      AppDaemon will traverse the folder hierarchy starting from the ``apps`` folder, and will exclude any directory whose name matches the configured exclude rule, as well as all its sub-folders.

      .. TODO: This part is not clear. Don't we want to exclude the parent directory `somedir`?

      **Note**: It is not possible to match multiple level directory names e.g., ``somedir/dir1``.
      In that case, the match should be on ``dir1``, with the caveat that if you have ``dir1`` anywhere else in the hierarchy, it will also be excluded.
    - No


  * - missing_app_warnings

      .. TODO: reference to ``apps.yaml` without having introduced it before
    - AppDaemon by default outputs a warning if it finds a Python file that has no associated configuration in an app config file.

      Set this parameter to ``0`` to suppress the warning. This is useful for instance to distribute Python files not strictly related to AppDaemon along with AppDaemon apps.
    - No

  * - invalid_config_warnings
    - AppDaemon by default outputs a warning if it finds an app config file file that doesn’t include ``class`` and ``module`` for an app.

      Set this parameter to ``0`` to suppress the warning.
      This is intended to ease the distribution of additional files along with apps.
    - No

  * - production_mode
    - - ``false``: AppDaemon checks for changes in Apps and app config files every second. This can save some processing power on busy systems.
      - ``true``: AppDaemon checks for changes in Apps and app config files only on restart

      Defaults to ``false``.

      This option can also be changed from within apps, using the ``set_production_mode`` API call.
    - No

  * - thread_duration_warning_threshold
    - AppDaemon monitors the time that each thread spends in an App.
      If a thread is taking too long to finish a callback, it may impact other apps.
      AppDaemon will log a warning if any thread is over the duration specified in seconds, and again each time that duration passes until the callback completes. The default is ``10`` seconds, setting this value to ``00`` will disable this check.
    - No

  * - log_thread_actions
    - If set to ``1``, AppDaemon will log all callbacks on entry and exit for the scheduler, events, and state changes.
      This can be useful for troubleshooting thread starvation issues.
    - No

  * - import_paths
    - Use this directive to add additional arbitrary directories to the python interpreter's search path. Directories must be fully qualified.
    - No

  * - discard_init_events
    - If set to ``1``, AppDaemon will discard all events that occur while an app is running it's initialize() method. This can be useful to avoid race conditions
      when callbacks are registered, and incoming events occu before the app has finished initializing. Note that this will prevent any event, including state changes,
      events and scheduler callbacks form being executed until initialize() is complete
    - No


.. _filters:

filters
-------

The use of filters allows you to run an arbitrary command against a file with a specific extension to generate a new ``.py`` file. The use-cases for this are varied, but this can be used to run a preprocessor on an app, or perhaps some kind of global substitute or any of a number of other commands.
When a filter is defined, AppDaemon looks for files in the ``appdir`` directory with the specified extension, and runs the specified command on them, writing the output to a new file with the specified extension.
The output extension would usually be a ``.py`` file which would then be picked up by normal app processing, meaning that if you edit the original input file, the result will be a new ``.py`` file that is part of an AppDaemon app which will then be restarted.

In addition, it is possible to chain multiple filters, as the filter list is processed in order - just ensure you end with a ``.py`` file.

**NOTE**: The following are toy examples, in a real-world scenario the ``command_line`` would be different.

Simple filter
^^^^^^^^^^^^^
A simple filter would look like this:

.. code:: yaml

  filters:
    - command_line: /bin/cat $1 > $2
      input_ext: cat
      output_ext: py

This would result in AppDaemon looking for any files with the extension ``.cat`` , invoking ``/bin/cat`` command on them and creating a file with an extension of ``.py``.
In the ``command_line``, ``$1`` and ``$2`` are replaced by the correctly named input and output files. In this sample filter, the output file is just a copy of the input, but this technique could be used with more advanced commands such as ``sed`` and ``awk``, or even ``m4`` if more complex manipulations are needed.

Chaining filters
^^^^^^^^^^^^^^^^
A chained set of filters might look like this:

.. code:: yaml

  filters:
    - command_line: /bin/cat $1 > $2
      input_ext: mat
      output_ext: cat
    - command_line: /bin/cat $1 > $2
      input_ext: cat
      output_ext: py

These filters will run in the defined order: starting from a ``.mat`` file, the first filter outputs a ``.cat`` file, then the second filter picks it up, outputting a final ``.py`` file, which can be used as a AppDaemon app in the usual way.

Distinct filters
^^^^^^^^^^^^^^^^
Finally, it is possible to have multiple unconnected filters like so:

.. code:: yaml

  filters:
    - command_line: /bin/cat $1 > $2
      input_ext: mat
      output_ext: .py
    - command_line: /bin/cat $1 > $2
      input_ext: cat
      output_ext: py

Here we have defined ``.mat`` and ``.cat`` files as both creating new ``.py`` files, unrelated to each other.


Advanced options
----------------

The following settings provide a high level of control over AppDaemon's internal functioning, but for most users they should be left at their default settings.

.. list-table::
  :widths:  10 70 10
  :header-rows: 1

  * - Name
    - Description
    - Default

  * - total_threads
    - The number of dedicated worker threads to create for running the apps.
      Normally, AppDaemon will create enough threads to provide one per app, or default to ``10`` if app pinning is turned off.

      Setting this to a specific value will turn off automatic thread management.
    -

  * - loglevel
    - The global log level for AppDaemon's main log. This can be set to ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR`` or ``CRITICAL``.
      The default is ``INFO``. Note that this value will be overridden by the `-D` command line flag, if it is set.
    - ``INFO``

  * - pin_apps
    - If ``true``, AppDaemon apps will be pinned to a particular thread.
      This should avoids complications around re-entrant code and locking of instance variables.
    - ``true``

  * - pin_threads
    - Number of threads to use for pinned apps, allowing the user to section off a sub-pool just for pinned apps.

      By default all threads are used for pinned apps.
    -

  * - threadpool_workers
    - Maximum number of worker threads to be internally used by AppDaemon to execute the calls asynchronously.
    - ``10``

  * - load_distribution
    - Algorithm to use for load balancing between unpinned apps.

      Possible values: ``round-robin``, ``random``, ``load``
    - ``round-robin``

  * - timewarp
    - Equivalent to the command line flag ``-t``, but this option takes precedence over the CLI flag.
    -

  * - qsize_warning_threshold
    - Total number of items on thread queues before a warning is issued.
    - ``50``

  * - qsize_warning_step
    - If total queue size is over ``qsize_warning_threshold``, issue a warning every ``<qsize_warning_step>`` times the utility loop executes (normally this is once every second).
    - ``60``

  * - qsize_warning_iterations
    - If set to a value greater than ``0``, when total queue size is over ``qsize_warning_threshold``, issue a warning every ``<qsize_warning_step>`` times the utility loop executes,
      but not until the queue size has been exceeded for a minimum of ``<qsize_warning_iterations>`` iterations.

      This allows you to tune out brief expected spikes in queue size.

    - ``5``

  * - uvloop
    - If ``true``, AppDaemon will use `uvloop <https://github.com/MagicStack/uvloop>`_ instead of the default Python ``asyncio`` loop.
      It is said to improve the speed of the loop.
      For more information about ``uvloop`` see `here <https://magic.io/blog/uvloop-blazing-fast-python-networking>`_.
    - ``false``

  * - namespaces
    - Configure one or more User Defined Namespaces and set their writeback strategy.

      Example:

      .. code:: yaml

        namespaces:
          andrew:
            # writeback is one of
            # `safe` or `hybrid`
            writeback: safe
          fred:
            writeback: hybrid

    -




.. _logs:

logs
====

This section is entirely optional. It consists of a number of log entries that describe both *system* and *user* logs.
The logs named ``main_log``, ``error_log``, ``diag_log``, ``access_log`` and ``audit`` have special significance and are used to describe AppDaemons *system* logs.
Any other named log under this section will result in the creation of a *user* log, which can be written to by your apps.

The built-in *system* logs are the following:

-  ``main_log`` is the path to where you want ``AppDaemon`` to
   keep its main log.
-  ``error_log`` is the name of the logfile for errors - this
   will usually be errors during compilation and execution of the apps.

   If ``errorfile = STDERR`` errors are sent to stderr instead of a
   file, if not specified, the output will be sent to STDERR.
-  ``diag_log`` is the name of the log file for diagnostic information. This will contain information form the ``log_thread_actions`` parameter, as well as information dumped from AppDaemon's internal state when the AppDaemon process is sent a ``SIGUSR1`` signal.
- ``access_log`` is the log that AppDaemon will write access information to for HADashboard and the admin interface.
- ``audit`` is the log for authentication and authorization audit events. If it is not configured, audit events are written to ``main_log``.

These logs do not need to be specified, but if any parameters are defined, they will override the defaults.

Home Assistant request failures and callback errors omit request payloads and callback
arguments from warning and error messages. These details can appear at ``DEBUG``
level, so enable debug logging only when needed and protect the resulting logs.
Home Assistant error messages, application exceptions, source lines and other
application-generated log messages can themselves contain sensitive data at any
level; review and restrict access to logs accordingly.

A simple logs section might look like this:

.. code:: yaml

    logs:
      main_log:
        filename: /export/pegasus/hass/appdaemon_test/logs/appdaemon.log
      access_log:
        filename: /export/pegasus/hass/appdaemon_test/logs/access.log
      error_log:
        filename: /export/pegasus/hass/appdaemon_test/logs/error.log
      diag_log:
        filename: /export/pegasus/hass/appdaemon_test/logs/diag.log
        log_generations: 5
        log_size: 1024
        format: "{asctime} {levelname:<8} {appname:<10}: {message}"
      test_log:
        name: TestLog
        filename: /export/pegasus/hass/appdaemon_test/logs/test.log

All directives are optional with the exception of ``name`` for user defined logs. The directives have the following meanings:

The directives are as follows:

-  ``filename`` (optional) is the path to where you want the file to be written. If the directive is not
   specified, the output is sent to STDOUT.
-  ``log_size`` (optional) is the maximum size a logfile will get to
   before it is rotated if not specified, this will default to 1000000
   bytes.
-  ``log_generations`` (optional) is the number of rotated logfiles that
   will be retained before they are overwritten if not specified, this
   will default to 3 files.
- ``format`` (optional) Format string for the log file - standard `str.format() logger format <https://docs.python.org/3.6/library/string.html#format-string-syntax>`__
- ``date_format`` (optional) - Format string to specify how the date is rendered in standard `datetime strftime() format <https://docs.python.org/3.6/library/datetime.html#strftime-strptime-behavior>`__
- ``output_format`` (optional) - ``text`` (the default) writes each line using ``format``. ``json`` writes one JSON object per line instead, for log collectors that parse structured logs; ``format`` and ``date_format`` don't apply to it. See below for the fields.
- ``filter_threshold`` (optional) - number of repetitions of a log line allowed before filtering starts (default is 1). Setting ``filter_threshold`` to zero will turn off log filtering entirely - since AppDaemon relies on this mechanism internally to prevent certain types of log loops, this is not recommended.
- ``filter_timeout`` (optional) - timeout for log filtering. Duplicate log entries that are output less frequently than this value will not have filtering applied (default is 0.9 seconds)
- ``filter_repeat_delay`` (optional) - when filtering, repeating messages will be printed out periodically every ``filter_repeat_delay`` seconds (default is 5 seconds)
- ``level_prefix`` (optional) - set to ``syslog`` to start each line with its syslog priority: ``<2>`` for CRITICAL, ``<3>`` ERROR, ``<4>`` WARNING, ``<6>`` INFO and ``<7>`` DEBUG (custom levels use the nearest standard level below them).
  This lets systemd-journald (``SyslogLevelPrefix=``, on by default for a service's output) and similar collectors record the real level of each line. journald starts a new entry at each newline or NUL character, and after ``LineMax`` bytes, so each of those parts is prefixed: every line of a traceback carries the level, and a line longer than journald's default ``LineMax`` (48K) is broken there.
  Only valid when ``filename`` is ``STDOUT`` or ``STDERR``. Log callbacks receive lines without the prefix.

Diagnostics generated internally while processing a log event, including core API calls made by a log callback, are not emitted as further log events. Application logger records remain eligible for subscriptions, subject to the existing log-loop avoidance rules.

If a ``DEBUG`` message led to the log event, records that are more severe than every message that led to them are emitted, and ``DEBUG`` records are not, including those of applications. Records from work in the executor are then only emitted if they are more severe. A log callback can still loop if it makes another application log at ``INFO`` or above, or if it handles ``DEBUG`` messages by setting timers or calling Home Assistant services.

Diagnostics remain in the configured logs, except for AppDaemon's own ``DEBUG`` messages that a ``DEBUG`` message led to.

Note: Filter parameters are set globally, but are applied to individual apps and modules within AppDaemon. This means that log messages interspersed from different apps or from AppDaemon itself even though different, will not reset the filtering of log messages from an individual app if they carry on repeating.

In the above example, a user-defined log called ``test_log`` has also been created this can be accessed from apps directly from its logger object, or from the self.log call as follows:

.. code:: python

    # Native logger
    testlogger = self.get_user_log("test_log")
    testlogger.info("Hello %s", "jim")
    # self.log()
    self.log("Hello", log="test_log")


Note that the AppDaemon logs use an enhanced formatter that allows interpolation of the App Name in the logger output as well as all the other standard fields. In addition, the ``{asctime}`` token will give the right results if time travel is in use. For example, the default logfile format for AppDaemon's main log is:

.. code:: python

  {asctime} {levelname} {appname:<20}: {message}

AppDaemon's default time format is ``%Y-%m-%d %H:%M:%S.%f%z``.

With ``output_format: json``, each line is a JSON object like this:

.. code:: json

    {"timestamp": "2025-06-20T08:30:15.123456-04:00", "level": "INFO", "app": "hello_world", "logger": "AppDaemon.hello_world", "message": "Hello from AppDaemon"}

``timestamp`` is ISO 8601 with a UTC offset and, like ``{asctime}``, follows AppDaemon's time zone and time travel. ``app`` is the same value as ``{appname}``.
When an exception is logged, its traceback is added as ``exception``, and a requested stack trace as ``stack_info``, so a record never spans more than one line.
Logs that alias ``main_log`` by default (``access_log`` and ``diag_log``) use its output format unless they are configured themselves, and the ``formatted_message`` passed to log callbacks is the JSON line.

-  ``total_threads`` (optional) - the number of dedicated worker threads to create for
   running the apps. Normally, AppDaemon will create enough threads to provide one per app, or default to 10 if app pinning is turned off. Setting this to a value will turn off automatic thread management.
-  ``pin_apps`` (optional) - When true (the default) Apps will be pinned to a particular thread which avoids complications around re-entrant code and locking of instance variables
-  ``pin_threads`` (optional) - Number of threads to use for pinned apps, allowing the user to section off a sub-pool just for pinned apps. Default is to use all threads for pinned apps.
- ``threadpool_workers`` (optional) - the number of max_workers threads to be used by AD internally to execute calls asynchronously. This defaults to ``10``.
- ``load_distribution`` - Algorithm to use for load balancing between unpinned apps. Can be ``round-robin`` (the default), ``random`` or ``load``
-  ``timewarp`` (optional) - equivalent to the command line flag ``-t`` but will take precedence
-  ``qsize_warning_threshold`` - total number of items on thread queues before a warning is issued, defaults to 50
-  ``qsize_warning_step`` - when total qsize is over ````qsize_warning_threshold`` a warning will be issued every time the ``qsize_warning_step`` times the utility loop executes (normally once every second), default is 60 meaning the warning will be issued once every 60 seconds.
-  ``qsize_warning_iterations`` - if set to a value greater than 0, when total qsize is over ````qsize_warning_threshold`` a warning will be issued every time the ``qsize_warning_step`` times the utility loop executes but not until the qsize has been excessive for a minimum of ``qsize_warning_iterations``. This allows you to tune out brief expected spikes in Q size. Default is 5, usually meaning 5 seconds.
-  ``uvloop`` (optional) - When ``True``, AD will switch from using default python asyncio loop, to utilizing the uvloop. This is said to improve the speed of the loop. More can be read `here <https://magic.io/blog/uvloop-blazing-fast-python-networking>`__ about uvloop.
- ``namespaces`` (optional) - configure one or more User Defined Namespaces and set their writeback strategy

.. code:: yaml

    namespaces:
        andrew:
          # writeback is safe or hybrid
          writeback: safe
        fred:
          writeback: hybrid

- ``use_dictionary_unpacking`` (optional) - when this option is set to true, AppDaemon will supply individual keyword arguments to your callback rather than a dictionary, suitable for use with the python dictionary unpack operator (**)

.. _secrets:

secrets
=======

AppDaemon supports the use of `secrets` in the configuration file, to allow separate storage of sensitive information such as passwords.
By default AppDaemon looks for a file called ``secrets.yaml`` or ``secrets.toml`` in the configuration directory.
You can configure AppDaemon to load a different secrets file by defining its path by defining a top-level ``secrets`` configuration.

The file should be a simple list of all the secrets. The secrets can be later referred to using the ``!secret`` directive in the configuration file, this works for both YAML and TOML, but AppDaemon expects the secrets file to have the same type as the file that references it.

An example ``secrets.yaml`` might look like this:

.. code:: yaml

    token: ABCDEFG
    appdaemon_key: password456

The secrets can then be referred to as follows:

.. code:: yaml

    appdaemon:
      api_key: !secret appdaemon_key
      threads: '10'
      plugins:
        HASS:
          type: hass
          token: !secret token
          ha_url: http://192.168.1.20:8123

.. _plugins:

plugins
=======

In the required ``plugins:`` sub-section, there will usually be one or more plugins with a number of directives introduced by a top level name. Some of these are common to all plugins:

-  ``type`` (required) The type of the plugin.
-  ``namespace`` (optional) - which namespace to use. This can safely be left out unless you are planning to use multiple plugins (see below)
- ``disable`` (optional) - if set to ``true``, the plugin will not be loaded - defaults to ``false``.

Plugins also support some optional parameters:

- ``refresh_delay`` - How often the complete state of the plugin is refreshed, in seconds. Default is 600 seconds.
- ``refresh_timeout`` - How long to wait for the state refresh before cancelling it, in seconds. Default is 30 seconds.
- ``persist_entities`` - If `True` all entities created within the plugin's namespace will be persistent within AD. So in the event of a restart, the entities will be recreated in the same namespace

The rest will vary depending upon which plugin type is in use.

HASS
----

To configure the HASS plugin, in addition to the required parameters above, you will need to add the following:

-  ``type:`` This must be declared and it must be ``hass``
-  ``ha_url`` (required for the ``hass`` plugin) is a reference to your home assistant installation and
   must include the correct port number and scheme (``http://`` or ``https://`` as appropriate)
-  ``ha_key`` should be set to your home assistant API password if you have one, otherwise it can be removed. This directive is deprecated - you should use the ``token`` directive instead
-  ``token`` (required) - set the long-lived token for access to your hass instance (see later for a description of how to create a long-lived access token)
-  ``cert_verify`` (optional) - flag for cert verification for HASS -
   set to ``False`` to disable verification on self-signed certs, or certs for which the address used doesn't match the cert address (e.g., using an internal IP address)
-  ``api_port`` (optional) - Port the AppDaemon RESTFul API will listen
   on. If not specified, the RESTFul API will be turned off.
-  ``retry_secs`` (optional) - If specified, AD will wait for this many seconds in between retries to connect to HASS (default 5 seconds)
-  ``plugin_startup_conditions`` - see `HASS Plugin Startup Conditions <#startup-conditions>`__
-  ``q_timeout`` (optional, 30 seconds) - amount of time to wait for a response from Home Assistant before returning an error
-  ``suppress_log_messages`` - (optional, false) - if set to true, all ``call_service()`` related log messages will be suppressed by default. Will be overridden by the ``suppress_log_messages`` argument in ``call_service()``

For example:

.. code:: yaml

    app_dir: /etc/appdaemon/apps

An example of the HASS plugin configured with YAML could look like the following:

.. code:: yaml

    secrets: /some/path
    log:
      accessfile: /export/hass/appdaemon_test/logs/access.log
      errorfile: /export/hass/appdaemon_test/logs/error.log
      logfile: /export/hass/appdaemon_test/logs/appdaemon.log
      log_generations: 3
      log_size: 1000000
    appdaemon:
      threads: 10
      time_zone: <time zone>
      api_port: 5000
      api_key: !secret api_key
      api_ssl_certificate: <path/to/root/CA/cert>
      api_ssl_key: <path/to/root/CA/key>
      plugins:
        HASS:
          type: hass
          ha_url: <some_url>
          token: <token>
          cert_verify: True
          namespace: default

Or in TOML:

.. code:: toml

  secrets = "/some/path"

  [log]
  accessfile = "/export/hass/appdaemon_test/logs/access.log"
  errorfile = "/export/hass/appdaemon_test/logs/error.log"
  logfile = "/export/hass/appdaemon_test/logs/appdaemon.log"
  log_generations = 3
  log_size = 1_000_000

  [appdaemon]
  threads = 10
  time_zone = "<time zone>"
  api_port = 5_000
  api_key = "api_key"
  api_ssl_certificate = "<path/to/root/CA/cert>"
  api_ssl_key = "<path/to/root/CA/key>"

  [appdaemon.plugins.HASS]
  type = "hass"
  ha_url = "<some_url>"
  token = "<token>"
  cert_verify = true
  namespace = "default"


Authentication
^^^^^^^^^^^^^^

HASS has recently moved to a new authentication model. For programs such as ``AppDaemon`` it is necessary to create a Long-Lived Access Token, then provide that token to AppDaemon with the ``token`` directive in the HASS plugin parameters. To create a Long-Lived Access Token for AppDaemon, do the following:

1. Login as the user that you want to create the token for and open the user profile. The profile is found by clicking the icon next to the ``Home Assistant`` label to the left of the web ui when the burger menu is clicked:

.. figure:: images/Profile.png
   :alt: Profile

2. At the bottom of the user profile is the Long-Lived Access Tokens section. Click on "Create Token"

.. figure:: images/create_token.png
   :alt: Create Token

This will pop up a dialog that asks you for the name of the token - this can be anything, it's just to remind you what the token was created for - ``AppDaemon`` is as good a name as any. When you are done click ``OK``

.. figure:: images/popup.png
   :alt: Popup


3. A new dialog will popup with the token itself showing:

.. figure:: images/token.png
   :alt: Token

Copy this string and add it as the argument of the ``token`` directive in your HASS Plugin section:

.. code:: yaml

    token: ABCDEF

A real token will be a lot longer than this and will consist of a string of random letters and numbers. For example:

``eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJpc3MiOiIwZmRkYmE0YTM0MTY0...``

4. A reference to your new token will be shown in the Long-Lived tokens section, and you can revoke access via this token at any time by pressing the delete icon. The token will last for 10 years.

.. figure:: images/list.png
   :alt: List

Startup Conditions
^^^^^^^^^^^^^^^^^^^^^^^

The HASS plugin has the ability to pause startup until various criteria have been met. This can be useful to avoid running apps that require certain entities to exist or to wait for an event to happen before the apps are started. These conditions are checked whenever the HASS plugin is started, including after restarts.  AppDaemon will not start the HASS plugin until all of these conditions are met.

When AppDaemon starts, it waits for all the loaded plugins to become ready before starting any apps. The ``plugin_startup_conditions`` prevent the HASS plugin from becoming ready until the conditions are met. Therefore, no apps will have their ``initialize`` method ran until the conditions are met.

Each condition only has to be met once in order to be completed. If while waiting for an event, a state condition goes from unmet to met and back again, the associated condition will still be considered met.

Example placement in ``appdaemon.yaml``:

.. code:: yaml

    appdaemon:
      plugins:
        hass:
          type: hass
          plugin_startup_conditions:
            delay: ...
            state: ...
            event: ...

delay
'''''

Delay startup for a number of seconds, for example:

.. code:: yaml

    delay: 10 # delays for 10s

state
'''''

Wait until a specific state exists or has a specific value or set of values. The values can be specified as an inline dictionary as follows:

- wait until an entity exists - ``state: {entity: <entity id>}``
- wait until an entity exists and has a specific value for its state: ``state: {entity: <entity id>, value: {state: "on"}}``
- wait until an entity exists and has a specific value for an attribute: ``state: {entity: <entity id>, value: {attributes: {attribute: value}}}``

Example to wait for an input boolean:

.. code:: yaml

    state:
      entity: input_boolean.appdaemon_enable # example entity name
      value:
        state: "on" # on needs to be in quotes

Example to wait for a light to be on full brightness:

.. code:: yaml

    state:
      entity: light.office_1 # example entity
      value:
        state: "on" # on needs to be in quotes
        attributes:
          brightness: 255 # full brightness

event
'''''

Wait for an event or an event with specific data

- wait for an event of a given type: ``{event_type: <event name>}``
- wait for an event with specific data: ``{event_type: <event name>, data: {service_data: {entity_id: <some entity>}, service: <some service>}}``

Example to wait for ZWave to complete initialization upon a HASS restart:

.. code:: yaml

    event:
      event_type: zwave.network_ready

Example to wait for an input button before starting AppDaemon

.. code:: yaml

    event:
      event_type: call_service
      data:
        domain: input_button
        service: press
        service_data:
          entity_id: input_button.start_appdaemon # example entity

MQTT
----

To configure the MQTT plugin, in addition to the required parameters above, you will need to add the following:


-  ``type:`` This must be declared and it must be ``mqtt``
-  ``namespace:`` (optional) This will default to ``default``
-  ``client_host:`` (optional) The IP address or DNS of the Broker. Defaults to 127.0.0.1 which is the localhost
-  ``client_port:`` (optional) The port number used to access the broker. Defaults to ``1883``
-  ``client_transport:`` (optional) The transport protocol used to access the broker. This can be either ``tcp`` or ``websockets`` Defaults to ``tcp``
-  ``client_clean_session:`` (optional) If the broker should clear the data belonging to the client when it disconnects. Defaults to ``True``
-  ``client_id:`` (optional) The client id to be used by the plugin, to connect to the broker. If not declared, this will be auto-generated by the plugin. The generated the client id can be retrieved within the app
-  ``client_user:`` (optional) The username to be used by the plugin to connect to the broker. It defaults to ``None``, so no username is used
-  ``client_password:`` (optional) The password to be used by the plugin to connect to the broker. It defaults to ``None``, so no password is used
-  ``client_cert:`` (optional) The certificate to be used when using SSL
-  ``tls_version:``  (optional) TLS/SSL protocol version to use. Available options are: ``auto``, ``1.0``, ``1.1``, ``1.2``. Defaults to ``auto``
-  ``verify_cert:`` (optional) This is used to determine if to verify the certificate or not. This defaults to ``True`` and should be left as True; if not no need having any certificate installed
-  ``event_name:`` (optional) The preferred event name to be used by the plugin. This name is what apps will listen to, to pick up data within apps. This defaults to ``MQTT_MESSAGE``
-  ``client_topics:`` (optional) This is a list of topics the plugin is to subscribe to on the broker. This defaults to ``#``, meaning it subscribes to all topics on the broker. This can be set to ``NONE``, if it is desired to use the subscribe service call within apps, to subscribe to topics.
-  ``client_qos:`` (optional) The quality of service (QOS) level to be used in subscribing to the topics. This will also be used as the default ``qos``, when publishing and the qos is not specified by the publishing app.
-  ``birth_topic:`` (optional) This is the topic other clients can subscribe to, to pick up the data sent by the client, when the plugin connects to the broker. If not specified, one is auto-generated
-  ``birth_payload:`` (optional) This is the payload sent by the plugin when it connects to the broker. If not specified, it defaults to ``online``
-  ``birth_retain:`` (optional) This tells the broker if it should retain the birth message. If not specified, it defaults to ``True``
-  ``will_topic:`` (optional) This is the topic other clients can subscribe to, to pick up the data sent by the broker, when the plugin unceremoniously disconnects from the broker. If not specified, one is auto-generated
-  ``will_payload:`` (optional) This is the payload sent by the broker when the plugin unceremoniously disconnects from the broker. If not specified, it defaults to ``offline``
-  ``will_retain:`` (optional) This tells the broker if it should retain the will message. If not specified, it defaults to ``True``
- ``shutdown_payload:`` (optional) This is the payload sent to the broker when the plugin disconnects from the broker cleanly. It uses the same topic as the ``will_topic``, and if not specified, defaults to the same payload message and ``will_payload``
- ``force_start:`` (optional) Normally when AD restarts, and the plugin cannot confirm connection to the MQTT broker, it keeps retrying until it has established a connection; this can prevent AD from starting up completely. This can be problematic, if AD is trying to connect to a Cloud broker, and the internet is down. If one is certain of the broker details being correct, and there is a possibility of the broker bring down (e.g., loss of internet connection if using an external broker), the ``force_start`` flag can be set to ``True``. This way AD will start up as usual, and when the broker is online, the plugin will connect to it. This defaults to ``False``. Administrative plugin reconnect and restart operations still wait for an actual broker connection before restoring applications or reporting success.

All auto-generated data can be picked up within apps, using the ``self.get_plugin_config()`` API

An example of the MQTT plugin could look like the following:

.. code:: yaml

     MQTT:
        type: mqtt
        namespace: mqtt
        verbose: True
        client_host: Broker IP Address or DNS
        client_port: Broker PORT Number
        client_id: Client_ID
        client_user: username
        client_password: password
        ca_cert: ca_cert
        tls_version: auto
        client_cert: mycert
        client_key: mykey
        verify_cert: True
        event_name: MQTT_EVENT
        client_topics:
           - hermes/intent/#
           - hermes/hotword/#

Or in TOML:

.. code:: toml

  [MQTT]
  type = "mqtt"
  namespace = "mqtt"
  verbose = true
  client_host = "Broker IP Address or DNS"
  client_port = "Broker PORT Number"
  client_id = "Client_ID"
  client_user = "username"
  client_password = "password"
  ca_cert = "ca_cert"
  tls_version = "auto"
  client_cert = "mycert"
  client_key = "mykey"
  verify_cert = true
  event_name = "MQTT_EVENT"
  client_topics = [ "hermes/intent/#", "hermes/hotword/#" ]


Creating a test app
===================

`This test app assumes the use of the HASS plugin, changes will be required to the app if another plugin is in use`.

To add an initial test app to match the configuration above, we need to
first create an ``apps`` subdirectory under the conf directory. Then
create a file in the apps directory called ``hello.py``, and paste the
following into it using your favorite text editor:

.. code:: python

    import hassapi as hass

    #
    # Hello World App
    #
    # Args:
    #

    class HelloWorld(hass.Hass):

      def initialize(self):
         self.log("Hello from AppDaemon")
         self.log("You are now ready to run Apps!")

Then, we can create a file called apps.yaml in the apps directory and add an entry for the Hello World App like this:

.. code:: yaml

    hello_world:
      module: hello
      class: HelloWorld

Or if we are using TOML:

.. code:: toml

  [hello_world]
  module = "hello"
  class = "HelloWorld"

App configuration is fully described in the `API doc <AD_API_REFERENCE.html>`__.

With this app in place we will be able to test the App part of AppDaemon
when we first run it.

Configuring the HTTP Component
------------------------------

The HTTP component provides a unified front end to `AppDaemon's Admin Interface`, `HADashboard`, and the `AppDaemon API`. It requires some initial configuration, but the dashboard and admin interface can be separately enabled or disabled. This component also creates a folder in the configuration directory called ``www``, if it doesn't exist. To serve custom static content like images, videos or html pages, simply drop the content into the www folder and it becomes available via the browser or dashboard. Content stored in this folder can be accessed using ``http://AD_IP:Port/local/<content to be accessed>``. Where `AD_IP:Port` is the url as defined below using the http component.

It has it's own top-level section in AppDaemon.yaml, and one mandatory argument, ``url``:

.. code:: yaml

    http:
        url: http://192.168.1.20:5050


-  ``url`` - the URL you want the HTTP component to listen on


To password protect ``AppDaemon`` use the ``password`` directive:

.. code:: yaml

    http:
        url: http://192.168.1.20:5050
        password: some_password

Or you can use the secret function and place the actual password in your
``secrets.yaml`` file:

.. code:: yaml

      password: !secret ad_password

To enable https support for the HTTP Component and by extension the HADashboard and Admin UI, add the following directives
pointing to your certificate and keyfile:

.. code:: yaml

    http:
        url: http://192.168.1.20:5050
        password: some_password
        ssl_certificate: /etc/letsencrypt/live/somehost/fullchain.pem
        ssl_key: /etc/letsencrypt/live/somehost/privkey.pem

AppDaemon uses websockets as the default protocol for streaming events from AppDaemon to the dashboard and admin interface so the dashboard can respond to events in real-time. Some older devices, e.g., original iPad models, do not support websockets. In this case, you may use the alternative socket.io protocol which has better support for older devices. To do this, set the ``transport`` parameter to ``socketio``. The default is ``ws`` which means the websockets protocol will be used:

.. code:: yaml

    http:
        transport: socketio

Additionally, arbitrary headers can be supplied in all server responses from AppDaemon with this configuration:

.. code:: yaml

    http:
      headers:
        My-Header-Here: "The Value Of My Header"

Headers are especially useful for dealing with CORS. In order to allow CORS from any domain, consider the following configuration:

.. code:: yaml

    http:
      headers:
        Access-Control-Allow-Origin: "*"

This component can also be used to setup custom static directories, which has contents within it that needs to be served using
AD's internal web server. This can range from images, videos, html pages and the likes. To do this, consider the configuration below:

.. code:: yaml

    http:
      static_dirs:
        videos: /home/pi/video_clips
        pictures: /home/pi/pictures

The above configuration assumes that the user has a folder, that has stored within it video clips from like cameras. To access
the videos stored in the video_clip folder via a browser or Dashboard, the url can be used ``http://AD_IP:Port/local/videos/<video to be accessed>``. Like wise, the pictures can be accessed using ``http://AD_IP:Port/local/pictures/<picture to be accessed>``. Using this directive does support the use of relative paths.

Health Endpoints
^^^^^^^^^^^^^^^^

The HTTP component serves two health endpoints at the root of the URL, for use by container orchestrators and
monitoring tools. They are available whenever the ``http`` component is configured, regardless of whether the API, the admin interface
or HADashboard are enabled. They take precedence over HADashboard, so a dashboard named ``livez`` or ``readyz`` is no longer reachable.

``GET /livez``
    Whether the AppDaemon process is alive and not wedged. It returns ``503`` only when the utility loop has made no progress for
    300 seconds (or ten times ``utility_delay``, if that is larger) plus the ``refresh_timeout`` of each enabled plugin, since the loop
    can wait that long for the plugins' state refreshes. Progress is the utility loop finishing an iteration or any app
    finishing its ``initialize()`` (successfully or not), wherever that was triggered from, such as a reload, an API restart or a plugin
    reconnect. A long reload of many apps is therefore not a stall.

    A single ``initialize()`` that never returns is a stall, deliberately: it blocks the utility loop, so no app reloads, plugin state
    refreshes or thread checks happen until it returns. The check names the app. A restart only helps if the hang is not deterministic;
    an app that always hangs will keep restarting under an orchestrator, with whatever backoff it applies, until the app is fixed.

    It never depends on a plugin: restarting AppDaemon does not fix an outage of Home Assistant, an MQTT broker or anything else it
    connects to.

``GET /readyz``
    Whether AppDaemon is doing its job. It returns ``503`` until startup has completed (plugins ready, apps initialized), while AppDaemon
    is stopping, and whenever a configured, enabled plugin is not connected and ready. Each enabled plugin is its own
    ``plugin:<name>`` check, named as in the ``plugins`` section (``HASS`` and ``MQTT`` in the examples below); with no plugins
    configured, only startup and apps are checked.

    Apps that failed produce only a ``warn``, so a broken user app does not get the instance pulled by an orchestrator. ``apps:failed``
    counts apps in the ``initialize_error`` and ``compile_error`` states, not apps that were not started because a dependency
    is not running.

The HTTP status code is the verdict: ``200`` for ``pass`` and ``warn``, ``503`` for ``fail``. The body follows the
`IETF health check draft <https://datatracker.ietf.org/doc/html/draft-inadarei-api-health-check>`__ with the content type
``application/health+json``. ``/livez`` reports a single check, ``utility:lastProgress``, whose ``observedValue`` is the time since
the last progress in seconds.

If a ``password`` is configured for the HTTP component, requests without valid credentials (the same ``x-ad-access`` header,
``api_password`` query parameter or dashboard cookie the API accepts) only receive the status code and ``{"status": ...}``; the ``checks``
detail is omitted. When no password is configured, the detail is always included, as with the API.

Example responses
'''''''''''''''''

The server decides what counts as stuck (see the thresholds above). How patient a probe is before acting on a failure is the client's
setting (``failureThreshold`` in Kubernetes, ``retries`` in Compose). Clients that read the JSON can also apply their own threshold
to ``observedValue``.

``/readyz``, passing, with valid credentials or no password configured:

.. code:: json

    {
      "status": "pass",
      "checks": {
        "appdaemon:startup": [{"status": "pass", "observedValue": true, "time": "2026-11-06T10:07:23+00:00"}],
        "plugin:HASS": [{"status": "pass", "observedValue": "connected", "time": "2026-11-06T10:07:23+00:00"}],
        "plugin:MQTT": [{"status": "pass", "observedValue": "connected", "time": "2026-11-06T10:07:23+00:00"}],
        "apps:failed": [{"status": "pass", "observedValue": 0, "time": "2026-11-06T10:07:23+00:00"}]
      }
    }

``/readyz``, a user app failed to initialize (HTTP ``200``):

.. code:: json

    {
      "status": "warn",
      "checks": {
        "appdaemon:startup": [{"status": "pass", "observedValue": true, "time": "2026-11-06T10:07:23+00:00"}],
        "plugin:HASS": [{"status": "pass", "observedValue": "connected", "time": "2026-11-06T10:07:23+00:00"}],
        "apps:failed": [{"status": "warn", "observedValue": 1, "time": "2026-11-06T10:07:23+00:00", "output": "failed: living_room_lights"}]
      }
    }

``/readyz``, one plugin disconnected, here ``MQTT`` (HTTP ``503``):

.. code:: json

    {
      "status": "fail",
      "checks": {
        "appdaemon:startup": [{"status": "pass", "observedValue": true, "time": "2026-11-06T10:07:23+00:00"}],
        "plugin:HASS": [{"status": "pass", "observedValue": "connected", "time": "2026-11-06T10:07:23+00:00"}],
        "plugin:MQTT": [{"status": "fail", "observedValue": "disconnected", "time": "2026-11-06T10:07:23+00:00", "output": "plugin is not connected and ready"}],
        "apps:failed": [{"status": "pass", "observedValue": 0, "time": "2026-11-06T10:07:23+00:00"}]
      }
    }

``/livez``, an app's ``initialize()`` never returned (HTTP ``503``):

.. code:: json

    {
      "status": "fail",
      "checks": {
        "utility:lastProgress": [{"status": "fail", "observedValue": 342.0, "observedUnit": "s", "time": "2026-11-06T10:07:53+00:00", "output": "no progress in 342s; app 'slow_app' has been initializing since 2026-11-06T10:02:11+00:00"}]
      }
    }

Any request without valid credentials when a password is configured gets only the status (HTTP ``200`` here, ``503`` on ``fail``):

.. code:: json

    {"status": "pass"}

To use ``/livez`` as a Docker Compose health check (the image includes ``curl`` for this):

.. code:: yaml

    services:
      appdaemon:
        image: acockburn/appdaemon:latest
        healthcheck:
          test: ["CMD", "curl", "-fsS", "-o", "/dev/null", "http://localhost:5050/livez"]
          interval: 30s
          timeout: 5s
          retries: 3
          start_period: 60s

This only works when the ``http`` component is configured, and the port must match the one in ``url``. The image does not define
a ``HEALTHCHECK`` of its own.

Configuring the Dashboard
-------------------------

Configuration of the dashboard component (HADashboard) is described
separately in the `Dashboard <DASHBOARD_INSTALL.html>`__ documentation.
Note that the dashboard depends on the HTTP section being configured to correctly function.

Configuring the API
-------------------

The AppDaemon App API is configured by adding a top-level directive to appdaemon.yaml:

.. code:: yaml

    api:

It takes no arguments.

Configuring the Admin Interface
-------------------------------

The updated admin Interface, new in 4.2.0 is a front end to AppDaemon that allows you to monitor it's inner workings such as
thread activity, registered callbacks and entities. Over time it is expected to evolve into a full management tool
for AppDaemon allowing the user to configure, troubleshoot and monitor all of AppDaemon's functions.

The Admin Interface is configured by first adding the HTTP Component and then also adding the top-level directive to appdaemon.yaml:

.. code:: yaml

    admin:

The Interface can be accessed using a web browser and pointing it to the HTTP component URL.

Note: the old admin interface can still be used by specifying the ``old_admin`` directive:

.. code:: yaml

    old_admin:

Accessing Directories via Apps
------------------------------

Directories used by AD internally either declared by the user or not, can be accessed by the user via apps. The following directories
are available:

- ``configuration``: self.config_dir
- ``apps``: self.app_dir
- ``dashboard``: self.dashboard_dir


Example Apps
============

There are a number of example apps under ``conf/examples`` in the `git
repository <https://github.com/home-assistant/appdaemon>`__ , and the ``conf/examples.yaml`` file gives sample parameters
for them.
