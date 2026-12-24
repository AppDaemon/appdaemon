adctl Command-Line Interface
============================

``adctl`` is the AppDaemon command-line management client. It is included in
the AppDaemon package and uses the AppDaemon Stream API for online operations.

Quick start
-----------

.. code-block:: console

   adctl --url http://localhost:5050 version
   adctl status
   adctl state list
   adctl state get sensor.temperature

State commands use the ``default`` namespace unless another namespace is
specified with ``--namespace`` or as a namespace/entity pair:

.. code-block:: console

   adctl state get --namespace default sensor.temperature
   adctl state get default/sensor.temperature

Offline authentication commands
--------------------------------

Phase 1 authentication management is available only while the AppDaemon
instance is stopped:

.. code-block:: console

   adctl --offline --config-dir /path/to/conf auth status
   adctl --offline --config-dir /path/to/conf auth password-policy
   adctl --offline --config-dir /path/to/conf auth bootstrap
   adctl --offline --config-dir /path/to/conf auth reset-password admin

Bootstrap prompts securely for a password and confirmation. Use ``--force`` on
bootstrap or password recovery to bypass strength requirements only; an
password is still required to be non-empty and within the technical input-size
limit. The commands report that managed external authentication is not active
yet: HTTP and stream authentication are unchanged in Phase 1.

Connection settings
-------------------

Connection settings are resolved in this order:

1. ``--url``
2. ``ADCTL_URL``
3. ``--profile``
4. ``ADCTL_PROFILE``
5. The default profile
6. ``http://localhost:5050``

Add and select profiles with ``profile`` commands:

.. code-block:: console

   adctl profile add home --url http://localhost:5050
   adctl profile use home
   adctl profile list
   adctl profile show home
   adctl profile remove home

Profiles are stored in ``adctl.toml`` under the platform-specific per-user
AppDaemon configuration directory. Use ``--client-config-dir`` to override
that location. This is separate from ``--config-dir``, which selects the local
AppDaemon server configuration directory for future offline operations.

Profile files contain URLs and profile metadata, not credentials. The optional
``adctl-secrets.toml`` file in the same client configuration directory can
contain a default password and profile-specific passwords:

.. code-block:: toml

   password = "default-password"

   [home]
   password = "home-password"

On POSIX systems, restrict this file so only its owner can read or write it.
Alternatively, supply credentials through ``ADCTL_PASSWORD`` or
``ADCTL_COOKIE``. ``ADCTL_PASSWORD`` takes precedence over file passwords.
Server URLs may use ``http``, ``https``, ``ws``, or ``wss`` and may include a
reverse-proxy path. They must not include user information, query strings,
fragments, or semicolon path parameters (including percent-encoded forms).
Validation cannot identify arbitrary secrets embedded in otherwise valid path
segments; do not put credentials in the URL.

Global options
--------------

Options are global and may be placed anywhere in the command line, including
after subcommands. For example, ``adctl state list --json`` and
``adctl --json state list`` are equivalent:

* ``--url URL``: connect to this AppDaemon server.
* ``--profile NAME``: select a saved connection profile.
* ``--offline``: select local/offline mode. Only ``version`` and local
  ``profile`` commands work without a server; state and status commands are
  not available offline. ``--offline`` cannot be combined with ``--url`` or
  ``--profile``.
* ``--config-dir PATH``: server configuration directory for future offline
  operations; it does not select client profile storage.
* ``--client-config-dir PATH``: override the directory containing client
  profiles and credentials.
* ``--timeout SECONDS``: positive finite connection and request timeout
  (default: 10).
* ``--json``: write machine-readable JSON to standard output.
* ``--verbose`` / ``-v``: write diagnostics to standard error.
* ``--quiet`` / ``-q``: suppress nonessential human-readable success messages.
  Errors are still reported, and JSON results are not suppressed.
* ``--color auto|always|never``: select color behavior. The default is
  ``auto``; ``--no-color`` or the ``NO_COLOR`` environment variable disables
  color.
* ``--yes`` / ``-y``: confirmation option reserved for destructive
  management operations; no such operations are currently implemented.

Output and errors
-----------------

JSON output is UTF-8 JSON with stable indentation and sorted object keys.
``version`` returns an object containing ``client_version`` and ``mode``; in
online mode it also includes ``server_version`` and
``stream_protocol_version``. ``status`` returns ``status``,
``server_version``, and ``stream_protocol_version``. Profile commands return
objects such as ``{"default": "home"}`` or ``{"removed": "home"}``.
State commands return the state data supplied by the Stream API. Successful
JSON results go to standard output; diagnostics and errors go to standard
error.

Errors use these process exit codes:

* ``0``: success
* ``1``: protocol or unexpected error
* ``2``: invalid argument or configuration
* ``3``: connection failure
* ``4``: authentication failure
* ``5``: permission denied
* ``6``: profile or state entity not found
* ``7``: operation conflict
* ``8``: timeout
* ``130``: interrupted by the user

Offline mode
------------

``--offline`` is reserved for local management operations. Phase 1 supports
the local client version and profile commands only; it does not implement
offline state or storage operations and does not access a database.

Current commands
----------------

* ``adctl version`` — local and, online, connected server versions
* ``adctl status`` — Stream API connection status
* ``adctl state list`` — state entities in a namespace (default: ``default``)
* ``adctl state get ENTITY`` — one state entity; missing entities exit with 6
* ``adctl profile add|list|show|use|remove`` — local connection profiles

Use ``-h``, ``--help``, or a trailing ``help`` token at every command level
for detailed usage. For example, ``adctl state get help`` displays the
``state get`` command help.
