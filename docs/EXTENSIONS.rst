AppDaemon Extensions
====================

Extensions are independently distributed Python packages that add functionality to
AppDaemon. They are distinct from apps and plugins:

* Apps implement automation behavior.
* Plugins connect AppDaemon to external systems.
* Extensions add package-owned web assets or executable process functionality.

Discovery and activation
------------------------

Install an extension with standard Python tooling such as ``pip`` or ``uv``. Extension
packages declare an entry point:

.. code-block:: toml

   [project.entry-points."appdaemon.extensions"]
   example = "appdaemon_extension_example:extension"

AppDaemon discovers this entry point without loading its Python value. It resolves a
package-relative ``manifest.toml`` using the installed distribution's file records.
This also supports PEP 660 editable installs, where AppDaemon uses non-importing
``direct_url.json`` metadata to locate source files.

Installed extensions remain inactive until explicitly enabled:

.. code-block:: yaml

   extensions:
     example:
       enabled: true
       example_setting: "value"

Unknown extension-specific values are passed to the extension context unchanged.
No persistent directory is created for disabled or stateless extensions.

The AppDaemon main log reports discovery, disabled extensions, initialization,
activation, shutdown and a startup summary at ``INFO`` level. The summary counts
incompatible extensions and discovery failures as failed. Set the ``_extensions``
module debug level to ``DEBUG`` for additional discovery, manifest and route
registration details. Extension configuration values and exception messages are
not included in framework log messages. An enabled extension that cannot be
discovered produces a warning but does not prevent AppDaemon from starting.

Operational inspection and enablement
-------------------------------------

The managed stream advertises ``admin_extensions_inspection_v1`` and
``admin_extension_enablement_v1`` without changing its protocol version.
``admin_extension_inventory`` requires ``state.read``; package/resource details
and persisted enablement changes require a managed administrator. Legacy
authentication cannot invoke these requests.

Inventory identities represent discovered packages and configured-but-undiscovered
extensions, not runtime generations. Runtime status remains authoritative and is
separate from current persisted intent and the configuration captured at startup.
The inactive statistic includes disabled, incompatible and failed discovered
extensions; the failed statistic does not include incompatible extensions.
Inspection exposes allowlisted public package metadata, capability-filtered UI
declarations, managed storage and attributable HTTP routes, not configuration
values, exception messages or dependency download URLs.

Enable/Disable edits only a directly editable YAML main configuration. TOML,
symlinks, referenced/ambiguous settings and nonliteral boolean values remain
inspectable but cannot be edited here. Requests capture the exact configuration
revision and serialize writes, preserve unrelated YAML text and file permissions,
reject detected concurrent changes and atomically replace the file. Noncooperating
external writers must still serialize edits: filesystem comparison followed by
replacement cannot eliminate every external check-to-rename race.

An acknowledgement confirms persisted intent, never activation or teardown.
Existing runtime instances, routes, tasks and contributions remain unchanged until
the owner uses the established AppDaemon restart mechanism. There is no hot unload,
automatic restart or package installation API. A lost acknowledgement is not proof
of failure; clients must reconcile before retrying and must not automatically
replay the write.

Admin cannot disable itself through this interface. Out-of-band recovery remains
available by editing ``extensions.admin.enabled`` in the main configuration and
restarting AppDaemon. Extension configuration forms remain under each extension's
existing contributed Configuration hierarchy, independently of this inventory.

Manifest
--------

The manifest is package-owned and must not be modified in AppDaemon's configuration
directory:

.. code-block:: toml

   [extension]
   id = "example"
   name = "Example Extension"
   description = "Reference AppDaemon extension"
   manifest_version = 1
   compatible_appdaemon = ">=4.6.0"

   [web]
   path = "/example"
   directory = "dist"
   entrypoint = "index.html"
   spa = false
   auth = "public"

   [[ui.navigation]]
   id = "example"
   label = "Example"
   icon = "box"
   path = "/"
   group = "Extensions"
   order = 20
   capabilities = ["state.read"]

Package name and version come from standard Python distribution metadata. The
manifest declares its extension identifier, schema version, optional AppDaemon
compatibility constraint, and web configuration.

UI contributions
~~~~~~~~~~~~~~~~

The optional ``[[ui.navigation]]`` array declares static navigation items. A
contribution requires a web root. Its local ``id`` (unique within the extension)
and extension id must be lowercase ASCII letters, digits, ``_`` or ``-``, starting
with a letter or digit, and at most 64 characters. ``label`` and ``group`` are
nonempty plain text of at most 80 characters, without control characters,
``<``, ``>`` or ``&``. ``icon``, if present, is a lowercase identifier beginning
with a letter and containing at most 48 ASCII letters, digits or hyphens; clients
choose how to render known identifiers. ``order`` is an integer from -100000 to
100000, defaulting to zero. ``capabilities`` is an optional array of distinct
capabilities registered with AppDaemon at discovery time; all are required.

``path`` is an extension-relative path, optionally beginning with ``/``; ``/``
denotes the web root. It accepts only ASCII letters, digits, ``-``, ``_``,
``.``, ``~`` and path separators. Empty internal, ``.`` and ``..`` segments,
percent encoding, URLs, query strings and fragments are rejected. AppDaemon
derives the final destination and the global ``extension-id:local-id``; a
manifest cannot choose an external origin or another extension's namespace.
Unknown contribution types and invalid metadata are rejected during discovery.
Existing manifests without ``[ui]`` are unaffected. Clients must render labels
as text and should treat unrecognized icon identifiers as a fallback icon.

``get_ui_contributions`` discovers these items over the stream; it does not
reveal the administrator-only extension registry. See :doc:`REST_STREAM_API`.
Navigation is advisory, not authorization: each destination and backend
operation must enforce its own policy.

Configuration contributions (version 1)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Extensions may contribute a tree to a host's Configuration navigation without
depending on Admin. This is additive to manifest schema version 1. It requires a
core release implementing configuration contributions; older core releases
reject this new ``[ui.configuration]`` section.

.. code-block:: toml

   [ui.configuration]
   version = 1

   [[ui.configuration.items]]
   id = "settings"
   label = "Example settings"
   icon = "settings"
   order = 30

   [[ui.configuration.items.children]]
   id = "general"
   label = "General"
   labels = { de = "Allgemein" }
   path = "/configuration.html"
   capabilities = ["state.read"]
   api = [{ path = "/api/configuration", methods = ["GET", "POST"] }]

Each node has a unique extension-local ``id`` throughout the tree. Core scopes
it as ``extension-id:local-id``; ``admin`` and ``appdaemon`` are reserved
configuration owners. Nodes use the navigation label, icon, order, path and
capability rules above. ``labels`` optionally maps locale tags to plain-text
labels; hosts prefer an exact locale, then its language, then ``label``.
``children`` can nest at most eight levels, with at most 200 nodes in total.
A node needs a ``path``, children, or both. A node's required capabilities
apply to its entire subtree. Core omits unauthorized nodes, empty categories,
and contributions from inactive extensions. Invalid configuration metadata is
logged and ignored without disabling the extension or other contributions.

The authenticated ``get_ui_contributions`` response includes
``configuration = {version: 1, items: [...]}`` alongside the existing
``navigation`` array. Paths are resolved under the extension web root and
IDs are scoped by core. Older clients may ignore this additive field; clients
must ignore unsupported configuration versions. Visibility is not
authorization: extension endpoints must independently enforce their own
authentication, capability policies, validation and storage rules.

Hosting and API bridge
~~~~~~~~~~~~~~~~~~~~~~

Admin renders built-in pages natively. Extension pages are hosted in a sandboxed
frame without same-origin access, top-navigation or popups; they remain
independently accessible at their normal extension routes. Admin passes
``locale`` and ``theme`` query parameters as hints, not translated data.
Extensions own their presentation, catalogs and font choices. Changing these
preferences reloads the frame and can discard unsaved edits. Browser frame
restrictions or a page's own security policy may prevent rendering; a standalone
link is always available. Admin checks initial page availability, but browsers
do not reliably expose every frame load failure.

An embedded page cannot use the host origin's APIs directly. For explicitly
declared extension-owned JSON endpoints, a version-1 message-port bridge is
available. Each page's optional ``api`` array contains at most 16 exact
extension-relative paths, each with a nonempty distinct ``methods`` array
selected from ``GET``, ``POST``, ``PUT``, ``PATCH`` and ``DELETE``. Declare only
the operations the page needs. No other paths, query strings, redirects, custom
headers or host APIs are exposed. Request and response JSON are limited to
64 KiB, and only one request can be in flight per frame.

The frame URL fragment contains ``ad-config=<nonce>``. The page creates a
``MessageChannel`` and transfers one port to its parent with a message
``{type: "appdaemon.configuration.connect", version: 1, nonce}``. Use the
page URL's origin as the parent target origin. Admin accepts only the current
frame, its ephemeral nonce, and an opaque-origin message. On the retained port,
Admin sends ``{type: "connected", version: 1}``; the page sends
``{type: "request", id, method, path, bodyJson?}``, where ``id`` is 1–64 ASCII
letters, digits, ``_`` or ``-`` and ``path`` exactly matches a declared
extension-relative API path. ``bodyJson`` is a JSON text string; ``GET`` has no
body. Responses contain ``{type: "response", id, status, json}`` with JSON text
or ``{type: "response", id, error}``. The bridge validates JSON syntax without
reserializing extension payloads, preserving JSON numeric precision. Errors
include ``not_allowed``, ``invalid_request``, ``busy`` and ``request_failed``.
Non-JSON error responses and HTTP 204 have ``json: null``. The bridge
does not expose response headers, session credentials or CSRF tokens; Admin
adds its own CSRF protection to mutation requests. The example extension
demonstrates both this bridge and direct standalone access.

The nonce is an ephemeral frame-channel binding, not an AppDaemon credential;
it is never sent to the server. Admin sends no referrer and revokes the bridge
on navigation, unmount or reconnection. Pages should use sidebar links for
navigation rather than navigating their frame. Sandboxing is defense in depth,
not complete security isolation: installed Python extensions execute with
AppDaemon's privileges, and browser/resource attacks remain possible.
Extensions must not return credentials or tokens through their own APIs, and
must not rely on the bridge or hidden navigation for authorization.

Lifecycle
---------

Executable extensions may export an object implementing:

.. code-block:: python

   class Extension:
       async def initialize(self, context):
           pass

       async def start(self):
           pass

       async def stop(self):
           pass

The public ``context`` provides:

* ``logger`` for extension-specific logging.
* ``extension_id`` and ``extension_version``.
* ``config`` containing enabled extension-specific settings.
* ``loop`` for asyncio access.
* ``data_dir`` is the legacy configuration-directory path, unchanged for
  compatibility. New managed resources must use ``storage_dir`` instead.
* ``storage_dir`` and ``shared_storage_dir`` for durable managed resources.
* ``config_dir`` for reading user configuration or migrating legacy resources.
* ``create_task()`` for scheduling extension tasks.
* ``add_cleanup()`` for synchronous or asynchronous lifecycle cleanup callbacks.
* ``register_user_preferences(definitions)`` for declaring per-user settings.
* ``register_http_endpoint(method, path, handler, auth=..., name=...)`` for HTTP routes.
* ``register_external_event(namespace, event)`` for a trusted general-event producer.
* ``set_external_service_policy(namespace, domain, service, policy)`` for a
  previously registered service.

Executable endpoints require an explicit ``auth="appdaemon"`` or ``auth="none"``.
The AppDaemon authentication policy uses existing cookie, header and API-password
conventions. The ``none`` policy is suitable for protocol endpoints or kiosk-style
applications that manage access separately.

For isolated managed integration, executable routes additionally accept an
``authorization`` policy from ``appdaemon.authorization``. The default is
administrator-only, including routes declared with ``auth="none"``. For
example, ``authorization=capabilities("state.read")`` requires that
capability; ``PUBLIC`` explicitly permits anonymous managed access.
``auth="appdaemon"`` still requires authentication even with a public policy.
Invalid supplied managed credentials are rejected. This does not change legacy
behavior or activate managed mode.

An event producer handle emits only its registered event and namespace. Its
payload is visible to listeners holding ``event.listen``: producers are
responsible for excluding state, logs and other sensitive information. Do not
reclassify events reflected from untrusted sources. Unclassified events remain
administrator-only in managed operation. The full matrix and registration
examples are in :doc:`REST_STREAM_API`.

Lifecycle activation occurs before aiohttp freezes its route table. All pending routes
are validated and then committed only after initialization and startup succeed. Failed
activation does not expose a partial route set and does not prevent unrelated AppDaemon
startup.

Executable routes must remain inside the extension-owned web namespace. If the
manifest has no web section, executable routes must use
``/extensions/<extension-id>/``. Dynamic aiohttp path parameters are not accepted
for executable extension endpoints. A web namespace cannot overlap reserved
AppDaemon routes or another extension's web namespace.
``/docs`` and all paths below it are reserved for Core's bundled documentation.
Extensions previously using this namespace must move their manifest web path
and executable routes to another namespace, such as ``/extensions/<extension-id>``.
The conflicting extension is rejected with a diagnostic; unrelated extensions
and AppDaemon continue starting.

Lifecycle activation and shutdown have bounded waits. A failed initialization or
startup call is stopped and cleaned up, registered tasks are cancelled, and
registered cleanup callbacks run in reverse registration order. Shutdown callbacks
for active extensions run concurrently so a slow extension does not block other
extensions from receiving shutdown notifications.

Persistent managed storage
--------------------------

The public ``context.storage_dir`` and ``context.shared_storage_dir`` properties
return ``pathlib.Path`` objects. Access creates the requested directory and its
parents if needed; disabled extensions and extensions that do not access these
properties do not create extension storage. Filesystem failures raise an error.
The directories use the core-managed ``.storage`` root, regardless of database
configuration:

.. code-block:: text

   <config>/.storage/extensions/<extension-id>/
   <config>/.storage/extensions/shared/

The private directory uses the stable manifest identifier, not the package or
display name. Identifiers using managed storage must be 1 to 64 lowercase ASCII
letters, digits, ``_`` or ``-``, starting with a letter or digit. ``shared`` is
reserved and cannot be an extension identifier. Symbolic links for the
``extensions`` directory or requested directory are rejected.

An extension may access its private storage when needed:

.. code-block:: python

   def save_report(context, content):
       destination = context.storage_dir / "report.txt"
       destination.write_text(content, encoding="utf-8")

Use ``shared_storage_dir`` only for resources governed by an agreed convention
and ownership contract. For example, Admin owns theme management under
``shared/themes/``; other extensions may consume those resources but must not
independently modify them. Validate resource names and content, avoid unsafe
links and use staged, atomic writes where appropriate. These directories are
not a security sandbox: extensions run with AppDaemon's process permissions.

``context.config_dir`` is the resolved user configuration directory. It is
provided for reading user-maintained configuration and migrating legacy data,
not as a new location for managed resources. Do not write mutable resources
inside installed extension packages. Package assets are immutable.

Managed data survives extension upgrades, disablement, re-enablement and package
uninstallation. Renaming a display name does not move it; changing an extension
identifier requires an explicit migration. Purging is a separate destructive
operation and is not provided by the extension lifecycle. Back up or copy the
entire configuration directory, **including hidden** ``.storage`` directories.
Existing core storage and the legacy ``data_dir`` are not moved automatically.

User preferences
----------------

During initialization, an extension may register preference definitions for its
own authoritative extension ID; it cannot select or replace another namespace.
The ID must use the managed extension identifier format: lowercase ASCII
letters, digits, underscores or hyphens, beginning with a letter or digit and
at most 64 characters. Core reserves ``admin``. For example:

.. code-block:: python

   from appdaemon.auth import PreferenceDefinition

   context.register_user_preferences({
       "compact": PreferenceDefinition(bool),
       "layout": PreferenceDefinition(str, choices=("list", "grid")),
   })

Keys must start with a lowercase ASCII letter and contain only lowercase ASCII
letters, digits, dots, underscores or hyphens, up to 128 characters. An
extension may register up to 64 keys. Supported value types are ``str``,
``bool``, ``int``, ``float``, ``list``, ``dict`` and ``type(None)``; optional
nonempty choices apply to scalar types. Values must be JSON-serializable and at
most 16,384 encoded characters. Registration is removed when activation fails
or the extension stops; stored preferences are not deleted.

The stream operations described in :doc:`REST_STREAM_API` derive the account
from the interactive session. Definition ownership does not restrict which
authenticated extension-origin code may read or update that account's
preferences; extension-origin isolation is not currently provided.

Web hosting
-----------

The existing AppDaemon aiohttp server serves package-owned assets. Asset paths are
resolved inside the installed package and cannot escape the manifest's declared
directory. Static manifest routes default to public access; set ``auth="appdaemon"``
when browser assets should use AppDaemon authentication.
In managed mode public static assets are served without using any supplied
credentials, including invalid or stale cookies. This grants no identity and
does not relax authentication on protected routes or streams.
Requests for the bare web namespace redirect to its trailing-slash URL so relative
asset links resolve correctly; query parameters are preserved.

Set ``spa=true`` to return the configured entry point for missing in-prefix routes.
Set ``spa=false`` to return 404 for missing assets.

Discovery API
-------------

When the existing AppDaemon API is enabled, ``GET /api/appdaemon/extensions`` returns
public metadata for discovered extensions. The response is authenticated according to
existing AppDaemon API conventions. It includes identifier, display name, version,
status and web entry point, but never user configuration or internal paths.

Development
------------

Build and install the reference package:

.. code-block:: bash

   cd examples/extension
   python -m build
   python -m pip install dist/appdaemon_extension_example-0.1.0-py3-none-any.whl

For source development:

.. code-block:: bash

   python -m pip install -e examples/extension

The source package is not bundled in the AppDaemon wheel and is not an AppDaemon
dependency. Upgrade with the normal Python package tooling. Uninstall with
``python -m pip uninstall appdaemon-extension-example`` and restart AppDaemon.

Security and trust
------------------

Executable extensions run trusted Python code inside the AppDaemon process. The
extension framework is not a process or Python sandbox. Third-party web applications
also execute under AppDaemon's origin. Only install and enable packages that are
appropriate to trust with access to the AppDaemon process and browser session.
