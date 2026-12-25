adctl Command-Line Interface
============================

``adctl`` is the AppDaemon command-line management client. It is included in
the AppDaemon package and uses the AppDaemon Stream API for online operations.

Quick start
-----------

.. code-block:: console

   adctl --version
   adctl --url http://localhost:5050 version
   adctl status
   adctl state list
   adctl state get sensor.temperature

``--version`` prints the local installed version without connecting. The
``version`` command can also report the server and Stream protocol versions.

State commands use the ``default`` namespace unless another namespace is
specified with ``--namespace`` or as a namespace/entity pair:

.. code-block:: console

   adctl state get --namespace default sensor.temperature
   adctl state get default/sensor.temperature

Online authentication management
--------------------------------

Use ``--interactive`` to prompt for a managed username and hidden password.
Each invocation uses the normal HTTP login and same-origin WebSocket session,
then logs out; credentials are not stored. Use HTTPS on untrusted networks and
configure trusted proxies as described in :doc:`CONFIGURE`. Normal login rate
limits apply, including successful attempts; frequent scripted invocations can
receive HTTP 429. Existing legacy credentials and ``ADCTL_TOKEN`` continue to
work for operations they authorize, but neither grants management access.
The client checks the managed login endpoint before prompting. When discovery
identifies an older server without identity discovery or an AppDaemon 5
server using legacy mode, it reports that management is unavailable and
suggests upgrading or enabling managed authentication. If the endpoint is
missing and the server requires legacy credentials before discovery, its mode
cannot be determined without credentials; check the server version, mode and
reverse-proxy path. A missing endpoint can also indicate a misconfigured proxy.
``auth whoami`` reports unsupported identity discovery rather than inventing
an identity when an older Stream server returns ``unavailable request``.

.. code-block:: console

   adctl --interactive auth user list --json
   adctl --interactive auth user create alice "Alice"
   adctl --interactive auth user create robot "Robot" --passwordless
   adctl --interactive auth user password-policy
   adctl --interactive auth group create operators --description "Operators"
   adctl --interactive auth capability list
   adctl --interactive auth group capability add operators state.read
   adctl --interactive auth user group add alice operators
   adctl --interactive auth user show alice

``auth user`` also provides ``update``, ``enable``, ``disable`` and ``delete``;
``auth group`` provides ``list``, ``show``, ``update`` and ``delete``. Both
membership and group capability commands provide ``add`` and ``remove``.
Use ``--yes`` for scripted destructive operations. User creation prompts for
the new password and displays the configured strength policy; ``--force``
explicitly overrides strength checks. Passwordless users cannot log in
interactively.

Personal account and credential management uses the same interactive login:

.. code-block:: console

   adctl --interactive auth account show
   adctl --interactive auth token create dashboard --capability state.read --json
   adctl --interactive auth token list
   adctl --interactive auth token show TOKEN_ID
   adctl --interactive auth token update TOKEN_ID renamed
   adctl --interactive auth token capability set TOKEN_ID --capability event.listen
   adctl --interactive auth token expiration set TOKEN_ID --expires-at 2030-01-01T00:00:00Z
   adctl --interactive auth token expiration set TOKEN_ID --never
   adctl --interactive auth token revoke TOKEN_ID --yes
   adctl --interactive auth session list
   adctl --interactive auth session show SESSION_ID
   adctl --interactive auth session revoke SESSION_ID --yes
   adctl --interactive auth session revoke-others --yes
   adctl --interactive auth session revoke-current --yes
   adctl --interactive auth session revoke-all --yes
   adctl --interactive auth password change --yes

Administrators can use ``--user USERNAME`` for token creation and filtered
token and session lists; ``--all`` lists all users. Use ``--admin`` to act on
another user's token or session ID, ``session revoke-all --user USERNAME``
for a selected user, and ``password reset USERNAME`` for an administrative
reset. Password commands prompt without echo; ``--force`` is an explicit
administrator-only strength-policy override.

Creation displays the token credential once, on standard output; save it
securely. ``--json`` makes the result suitable for deliberate capture and
``--quiet`` is rejected for creation. Inspection never reveals the
credential. If the creation response is lost, inspect the token list, revoke
the unknown token and create a replacement. Credentials are not saved to
configuration. A server error can also occur after a mutation commits; treat
an unsuccessful creation response as potentially ambiguous and inspect
before attempting another creation.

Commands normally log out their temporary session. A cleanup network failure
may leave a session active; inspect and revoke abandoned sessions. Revoking
the current session or changing its password can close the connection before
confirmation. In that case the result is ambiguous: reauthenticate and
verify, without automatically retrying. ``revoke-current`` resolves the
current session within the same invocation; session IDs shown by an earlier
invocation identify its already-logged-out temporary session.

Offline authentication commands
--------------------------------

Authentication writes require the AppDaemon instance to be stopped:

.. code-block:: console

   adctl --offline --config-dir /path/to/conf auth status
   adctl --offline --config-dir /path/to/conf auth password-policy
   adctl --offline --config-dir /path/to/conf auth bootstrap
   adctl --offline --config-dir /path/to/conf auth validate
   adctl --offline --config-dir /path/to/conf auth reset-password admin

Bootstrap prompts securely for a password and confirmation. Bootstrap creates
the user and administrator membership in one transaction. Use ``--force`` on
bootstrap or password recovery to bypass strength requirements only; a
password is still required to be non-empty and within the technical input-size
limit. Invalid passwords and mismatched confirmations can be retried, or
cancelled with Ctrl-C or end-of-file. Password prompts and policy messages go
to standard error so successful ``--json`` output remains machine-readable.
The server always enforces the password policy for online operations.
Bootstrap does not change the selected authentication mode.

``auth status`` reads the configured database without modifying it and can be
used while AppDaemon is running; its results are diagnostic, not a transaction
across concurrent changes. It reports the resolved database path. Bootstrap
and recovery require an existing ``appdaemon.toml`` or ``appdaemon.yaml`` in
the selected directory. ``auth validate`` takes the same ownership locks,
initializes and migrates the configured database, validates the configuration
and proxy networks, and verifies an enabled administrator with a password.
It can create or migrate database files but never changes configuration files,
their permissions, secret references or legacy passwords. Validation does not
activate managed authentication. No configuration rewriting or atomic replacement
is implemented. With AppDaemon stopped, back up the selected file, run
``auth bootstrap`` and ``auth validate``, and manually add
``mode: managed`` under the existing YAML ``auth`` section, or
``mode = "managed"`` under the TOML ``[auth]`` table. Preserve other values and
secret references; do not create a duplicate section. Start AppDaemon and sign
in at ``/auth/login``. If necessary, stop it and run ``auth reset-password
admin`` to recover access before restarting. Legacy password compatibility is
not enabled by this process. As with normal directory-based startup, TOML takes
precedence when both exist. These commands do not support selecting a custom
configuration filename; use the conventional configuration file for offline
administration.

Default, relative and absolute SQLite database paths are supported. AppDaemon
and offline writes take an exclusive operating-system lock associated with the
resolved database path, including across configuration directories and symbolic
links. They fail if another owner holds the lock. Stop older AppDaemon versions
before upgrading or administering a shared database: they do not take this
database-scoped lock. Lock files are persistent metadata, not evidence that a
process is running; do not delete them while a process may hold them. Hard-linked
databases, paths containing ``?`` or ``%``, and filesystems without reliable
cross-process advisory locks are unsupported. Direct database modifications
do not participate in this coordination. A stopped configuration using the
default or relative database can be copied to another directory; stale lock
files do not prevent acquiring ownership there. An absolute database path
continues to refer to its original external location.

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
Alternatively, supply legacy credentials through ``ADCTL_PASSWORD`` or
``ADCTL_COOKIE``. ``ADCTL_PASSWORD`` takes precedence over file passwords.
For managed servers, ``ADCTL_TOKEN`` supplies a managed access token
for online commands and takes precedence over both legacy credentials without
fallback. It is not stored in profiles or accepted as a command argument; use
an appropriately protected environment and avoid putting secrets in shell
history. Managed authentication must be explicitly configured.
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
* ``--interactive``: prompt for a temporary managed interactive session.
* ``--profile NAME``: select a saved connection profile.
* ``--offline``: select local/offline mode. Offline authentication provisioning,
  ``version`` and local ``profile`` commands work without a server; state and
  online status commands do not. ``--offline`` cannot be combined with
  ``--url`` or ``--profile``.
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
* ``--yes`` / ``-y``: confirm destructive management operations.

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

``--offline`` supports the local client version, profiles and authentication
provisioning and recovery. It does not provide offline state operations.

Current commands
----------------

* ``adctl version`` — local and, online, connected server versions
* ``adctl status`` — Stream API connection status
* ``adctl state list`` — state entities in a namespace (default: ``default``)
* ``adctl state get ENTITY`` — one state entity; missing entities exit with 6
* ``adctl auth whoami`` — current online identity and advisory capabilities;
  supports ``--json``. Older servers may not support identity discovery.
* ``adctl auth status|password-policy|bootstrap|validate|reset-password`` — offline
  authentication inspection, provisioning and recovery
* ``adctl profile add|list|show|use|remove`` — local connection profiles

Use ``-h``, ``--help``, or a trailing ``help`` token at every command level
for detailed usage. For example, ``adctl state get help`` displays the
``state get`` command help.
