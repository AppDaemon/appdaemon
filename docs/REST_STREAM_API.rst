Stream Docs (High Level):
=========================

The stream provides a framework for JSON based requests and responses.

Requests are JSON objects that contain a "request_type" key.
Optionally "request_id" can be sent in order to track the response.
The "data" key is used for data to be sent to the request.

Request responses come with a "response_type" key equal to the request_type. If "request_id" was sent, "response_id" will be provided. "response_success" will be true or false. If false, "response_error" will be provided. Request responses include "request", which contains the original request, except that ``hello`` and ``get_auth_context`` responses omit its data and other fields to avoid echoing credentials. Successful responses include "data", which is an empty object when the request returned no data. If a non-null request_id is sent, a response message will always be generated, even if there is no data. Subscription updates use a different message structure.

The following requests types are established:

Python Stream client
--------------------

The asynchronous ``appdaemon.stream_client.StreamClient`` can be used without
the ``adctl`` CLI. It supports concurrent requests and correlates responses
by request ID:

.. code-block:: python

    import asyncio
    from appdaemon.stream_client import StreamClient, StreamClientError

    async def main():
        try:
            async with StreamClient(
                "http://localhost:5050", client_name="my-application"
            ) as client:
                state = await client.request("get_state", {"namespace": "default"})
                print(state)
        except StreamClientError as error:
            print(f"Stream request failed: {error}")

    asyncio.run(main())

``password``, ``cookie``, ``token``, and a positive timeout in seconds may be
passed to the constructor. Password takes precedence over a legacy cookie;
``token`` cannot be combined with either. Managed tokens require explicitly
configured managed mode.
``client_name`` defaults to ``appdaemon-stream-client``. The client exposes
``server_version`` and ``stream_version`` after connecting. Server URLs may
include a reverse-proxy path, but not user information, query strings,
fragments, or semicolon path parameters, including percent-encoded forms. URL
validation cannot identify arbitrary secrets in otherwise valid path segments.

For a managed handshake, ``client.auth_context`` contains the advisory identity
metadata, and ``await client.get_auth_context()`` fetches current information.
``client.has_capability("state.read")`` returns a boolean when capabilities
are known, or ``None`` if metadata is absent. Metadata is cleared on disconnect
and refreshed on reconnect. An access-token handshake fails if the server does
not confirm that authentication method; it never falls back to legacy access.
Capabilities are not client-side authorization enforcement.

Unsolicited ``event`` and ``state_changed`` messages can be consumed with
``await client.next_event()``. Their queue holds up to 128 messages; when full,
the oldest is dropped and ``client.dropped_events`` is incremented. During and
after shutdown, queued notifications can be drained, after which
``next_event()`` raises the connection's closing error. Pending event waiters
are notified of closure.

``await client.request_with_id(...)`` returns a ``StreamResponse`` containing
``request_id`` and ``data``. For ``listen_event`` and ``listen_state``,
``data`` is the subscription handle used for cancellation; notifications use
the originating ``request_id`` as their ``response_id``. Ordinary
``request()`` continues to return only response data. Request timeouts cover
waiting to send, sending, and receiving the response.

Socket shutdown is bounded; if a WebSocket close handshake stalls, the client
closes the underlying session. A transport operation that ignores cancellation
may finish in the background; the client retains unclosed resources so
``close()`` can be retried. The client's ``StreamClientError`` subclasses are
``InvalidArgumentError``,
``ConnectionError``, ``AuthenticationError``, ``PermissionDeniedError``, ``ProtocolError``, and
``TimeoutError``. Import them from ``appdaemon.stream_client``. They have no
CLI process-exit semantics.

hello
-----

Requires a client_name key
Accepts a password key with a plain text password
Accepts a cookie key with a browser authorization cookie
Will allow no password if none is set in AD config.
When both are supplied, a valid password is accepted first; otherwise a valid
cookie is accepted. These rules apply in legacy mode. Legacy cookies must use the
configured bcrypt work factor; mismatched or malformed cookies are rejected
before verification. This intentionally rejects previously accepted stream
cookies created with a different work factor.

Clients are not required to supply a protocol version. On success,
``data.version`` is the AppDaemon application version, while
``data.stream_version`` is the independent integer stream protocol version.
For example:

.. code-block:: json

    {
      "request_type": "hello",
      "request_id": "hello-1",
      "data": {"client_name": "example"}
    }

.. code-block:: json

    {
      "response_type": "hello",
      "response_id": "hello-1",
      "response_success": true,
      "data": {"version": "5.0.0", "stream_version": 1,
               "features": ["ui_contributions"]},
      "request": {
        "request_type": "hello",
        "request_id": "hello-1"
      }
    }

The application version shown is an example. Successful and failed ``hello``
responses include only the request type and optional request ID in ``request``.
Clients must not rely on the server echoing the handshake data.
The optional ``data.features`` array advertises additive operations. Older
servers omit it. ``ui_contributions`` advertises ``get_ui_contributions``;
the stream protocol version remains 1.

Application configuration protection and inspection
---------------------------------------------------

``admin_app_args_redacted_v1`` indicates that external state snapshots,
``get_state``, REST state responses and live state events replace
``attributes.args`` on ``admin`` entities with a safe object. For known apps,
it contains at most the literal ``class`` and ``module`` values read without
resolving file references. Values sourced from secrets, environment variables,
includes, unavailable files, or ambiguous app identities are omitted; other
configuration arguments are never copied. External ``app_created`` and
``app_edited`` events retain only the application name. Legacy and managed
clients receive this same projection; internal app arguments are unchanged.
For scheduler, state, event and log callback entities, ``attributes.kwargs``
contains argument names mapped to type metadata such as
``{"message": {"type": "string"}}``. Values and nested contents are never
sent, regardless of parameter name. This security correction also applies to
REST, snapshots and live events for legacy clients: consumers that previously
read callback argument values must handle the redacted structure. Registered
arguments remain unchanged internally, including for manual scheduler runs.
Managed streams advertise ``admin_callback_args_redacted_v1`` when this
projection is available.
The security restriction applies to all clients without an unsanitized
fallback. Stream protocol version 1 is retained to preserve the existing
message structure; additive inspection operations use feature negotiation.

Managed servers advertising ``admin_apps_inspection_v1`` support
``admin_app_inventory`` with empty data, requiring ``state.read``. It lists
known configured applications and available runtime and path metadata.
Servers advertising ``admin_app_dependency_status_v1`` also return
``dependency_status`` for each application. Its state is ``blocked``,
``clear`` or ``not_applicable``; blocked entries include ``blocked_by`` items
with a dependency ``kind`` and ``name``. The current kind is ``application``
and uses declared runtime application dependencies, not module dependencies.
The string kind permits future dependency categories without changing this
shape. Clients must use this metadata only when negotiated and present; older
servers or responses without it retain their legacy status presentation.
``admin_app_configuration`` takes ``{"app": "<name>"}`` and requires a
currently authorized managed administrator. It returns unresolved file
configuration and ``loaded_comparison`` (``matches``, ``different``,
``unknown`` or ``unavailable``); loaded values are never returned. Secret,
environment and include references are not expanded. Configuration without
reliable file provenance is unavailable, rather than falling back to resolved
arguments. Clients should renegotiate both features on reconnect and must not
fall back to unprotected feeds on older servers.

Application lifecycle operations
--------------------------------

Managed administrators can use ``admin_app_lifecycle_impact`` when the server
advertises ``admin_app_lifecycle_impact_v1``. Its data contains ``app``,
``action`` (``start``, ``stop`` or ``restart``), ``generation`` and
``config_revision`` from the current inventory. It returns an
``impact_revision``, lists of applications to stop, restore or conditionally
restore, and any dependencies blocking the target.

Servers advertising ``admin_app_lifecycle_v1`` accept
``admin_app_lifecycle`` with those fields and a caller-generated
``operation_id``. Include the preview's ``impact_revision`` to bind
confirmation to that impact; requests affecting other applications require
it. Generation, configuration and impact are revalidated before execution.
An accepted response acknowledges the request, not completion.
``admin_app_lifecycle_status`` takes the ``operation_id`` and returns the
operation's status and per-application effects when available. Operation
records are bounded and in-memory, so an unavailable record does not imply
success. Do not automatically replay a mutation after a lost response: its
outcome may be unknown. These features are additive to stream protocol 1.

User preferences
----------------

Interactive managed sessions may use ``self.preferences.get`` and
``self.preferences.set``. Both requests take a ``namespace``. Set requests also
take a ``preferences`` object. The account ID is derived from the authenticated
session; requests cannot supply or select another account. Core reserves and
registers ``admin`` with ``theme`` (string), ``language`` (``auto``, ``en``
or ``en-XA``), and ``background-graphics`` (boolean).
``metrics.<page>.collapsed`` (boolean) is also supported for the threads,
states, callbacks, scheduler, apps, plugins, events, services and logs pages.
Other namespaces and keys must be registered by their owning extension. Unknown namespaces, unknown
keys and values that do not match their definitions are rejected. Values must
also be JSON-serializable and fit within the per-value limit. Unregistered
stored keys are ignored rather than deleted.

Definition ownership does not authenticate the browser code making a request:
any authenticated interactive session may access its own preferences in any
registered namespace. An extension's Python code runs in the AppDaemon process,
not in a security sandbox. Stronger isolation between extension origins would
require a separate authenticated extension-origin mechanism.

The preference facility is additive and does not change stream protocol
version 1. It uses the existing AppDaemon persistent database and migrations.

Plugin inspection
-----------------

Managed servers advertising ``admin_plugins_inspection_v1`` support the
read-only ``admin_plugin_inventory`` request with empty data and ``state.read``.
It is not available to legacy principals. The response is a list of configured
instances with ``name``, ``type``, ``namespaces``, ``disabled``, ``registered``,
``connected`` and ``started``. Only literal structural identifiers verified
against the unresolved configuration are returned. Type, namespaces and
disabled status are null if reference-derived or inconsistent with the
loaded runtime; if names cannot be verified, the inventory is unavailable.
Configuration dictionaries, connection strings and credentials are never
returned.

``registered`` indicates an instantiated plugin, not a connection. A null
``connected`` means no reliable connection signal is available; built-in HASS
reports websocket transport state and built-in MQTT reports its client
connection state. ``started`` is true or false only when startup or inactivity
has been reported to the plugin manager; null means it has not been reported.
The nullable ``requests_sent`` and ``updates_received`` counters are reported
by the current built-in HASS or MQTT plugin instance and may not count every
interaction.
``payload_sample`` is null until a supported instance has been sampled; otherwise
it contains ``sent_per_second``, ``received_per_second``, ``sampled_at`` and
``interval_seconds``. Rates use the actual elapsed monotonic time between samples
on the existing ten-utility-cycle cadence and reset with the plugin instance.
They measure application payload bytes, not network bandwidth. HASS counts UTF-8
WebSocket text, POST bodies for requests receiving a response, and decoded HTTP
response bodies consumed by the plugin. Unread error and unsupported HTTP bodies
are excluded. MQTT counts accepted publish payloads and received message payloads,
including configured birth and shutdown publishes; it excludes protocol traffic,
topics and broker-generated will messages. Custom plugins report null.
The inventory is a snapshot and does not provide connection history, retry
counts or errors. This additive operation leaves stream protocol version 1 and
existing legacy streams unchanged.

get_log_sources
---------------

Managed WebSocket servers advertising ``log_sources_v1`` support
``get_log_sources``, which requires ``logs.read`` and an empty data object.
The response is a list of configured logical sources with ``id``, ``name``,
and ``canonical_id`` fields. Aliases refer to their canonical source ID;
``canonical_id`` is null if an alias cannot be resolved. Discovery does not
open log files or report their paths. When no name is configured, ``name`` is
the source ID. Discovery does not indicate whether a
destination is currently readable. This feature advertises discovery only;
it does not advertise structured history or a live synchronization contract.

Structured log feed
-------------------

Managed WebSocket servers advertising ``structured_logs_v1`` support
``listen_log_feed``, ``cancel_log_feed`` and ``get_log_file``. All three
require ``logs.read``. A connection can have one log feed, shared across
sources. The feed snapshots a bounded in-memory ring at subscription time and
then sends ``log_feed_update`` notifications using the subscription request
ID. The snapshot and each update contain a server ``epoch``, a global
``sequence``, ``records``, a ``gap`` flag and the number of records
``evicted``. Each record contains its canonical ``source``, UTC ``timestamp``,
``level``, literal Python ``logger``, ``message``, ``exception``, ``stack``,
``sequence`` and ``truncated`` flag.

To resume, pass the last processed ``epoch`` and ``after`` sequence to
``listen_log_feed``. If the epoch changed, records were lost, or the cursor
is no longer retained, ``gap`` is true and the returned records are the
currently retained snapshot. Clients must replace their prior retained
snapshot in that case. No replay is promised across a restart or beyond the
ring's 4,000-record and 4 MiB limits. Oversized record fields are truncated.
History begins when the current logging subsystem starts and does not include
older file contents.

``get_log_file`` takes a configured source ID and optional ``max_bytes`` from
1 through 262144 (default 65536). It returns the tail of the current regular
file as raw UTF-8 text with a ``truncated`` flag. Console destinations and
unavailable files return an error. File history is not parsed into records and
has no synchronization boundary with the live feed. Source IDs never specify
paths. ``cancel_log_feed`` takes the feed ``handle`` returned by subscription.

get_ui_contributions
--------------------

Requires an authenticated stream principal, but not administrator access.
Unauthenticated legacy connections cannot use this operation. The response
includes static navigation from active extensions only. Each entry is filtered
against the principal's current effective capabilities: all requirements must
match, and a scoped token never inherits its owner's other capabilities.
Entries without requirements are visible to any authenticated principal.
The response contains no extension configuration, distribution information or
internal paths. Results are ordered by group, order, then global id.

.. code-block:: json

    {"request_type": "get_ui_contributions", "request_id": "nav-1", "data": {}}

.. code-block:: json

    {"response_type": "get_ui_contributions", "response_id": "nav-1",
     "response_success": true,
     "data": {"navigation": [
       {"id": "example:example", "label": "Example", "icon": "box",
        "path": "/example/", "group": "Extensions", "order": 20}
     ]},
     "request": {"request_type": "get_ui_contributions",
                 "request_id": "nav-1", "data": {}}}

``icon`` may be absent. Visibility is not authorization: extensions must
protect their destinations and operations independently. Request discovery
again after reconnecting or a permission change; managed streams may close
when credentials or effective capabilities change. Clients should feature-detect
and tolerate older servers without this operation. See :doc:`EXTENSIONS` for
manifest validation and the static-only scope.

Managed authentication
----------------------

The transport matrix is:

* WebSocket: legacy by default; managed token and browser-session
  handshakes when managed mode is selected.
* SockJS and Socket.IO: legacy only; managed construction is explicitly rejected.

A managed WebSocket requires ``hello`` before protected requests.
Credential selection is: an explicit ``data.token``, then the upgrade request's
``ad_session`` cookie, then legacy password/cookie only if explicitly enabled.
A selected invalid managed credential fails without fallback. A repeated
authenticated ``hello`` fails; reconnect to change identity. Non-browser token
clients need no Origin header. Session-cookie authentication requires an
explicit same-origin ``Origin``; missing, malformed, or cross-site origins are
rejected. For explicitly trusted single-hop proxies, HTTP and WebSocket
authentication use the same validated external origin and client address.
See :doc:`CONFIGURE` for the required headers and trust boundary.

For example, a token client sends:

.. code-block:: json

    {"request_type": "hello", "request_id": "1",
     "data": {"client_name": "example", "token": "ad_at_..."}}

A browser sends the same ``hello`` without ``token``; its WebSocket upgrade
automatically carries the HttpOnly session cookie. JavaScript must not read,
copy, or retransmit that cookie. Successful managed responses add:

.. code-block:: json

    {"auth": {"principal": "user:11111111-1111-4111-8111-111111111111",
              "user_id": "11111111-1111-4111-8111-111111111111",
              "username": "example", "display_name": "Example",
              "auth_method": "access_token", "is_administrator": false,
              "capabilities": ["state.read"]}}

This object appears inside the normal ``hello`` response's ``data`` alongside
``version`` and ``stream_version``. ``get_auth_context`` is an authenticated
request returning the same identity format, refreshed from the server. Token
capabilities are restricted to effective token privileges, including for
administrator-owned tokens. Metadata is advisory and does not enforce access.
Older servers may omit it or not support ``get_auth_context``.
For managed users, ``principal`` is ``user:`` followed by the immutable user
UUID. ``username`` and ``display_name`` are mutable current attributes, not
identity keys. When either changes, managed connections for that user close
and must reconnect and refresh ``hello`` metadata and subscriptions.
Their otherwise-valid sessions and tokens remain valid. Group renames do not
disconnect clients or alter effective permissions.

An invalid selected credential produces a normal stream error, without echoing
the credential:

.. code-block:: json

    {"response_type": "hello", "response_id": "1",
     "response_success": false, "response_error": "authorization failed",
     "request": {"request_type": "hello", "request_id": "1"}}

Meaningful incoming requests can record session activity without reviving an
expired or revoked session or extending its absolute lifetime. Server events
and WebSocket heartbeats do not extend activity. Managed requests evaluate
current permissions. In the managed WebSocket implementation, outgoing
subscription messages and responses are serialized and reauthorized after
acquiring the connection's send lock. Messages waiting for that lock are
dropped if their credential or required permission is no longer valid, the
snapshot is temporarily unavailable, or their subscription was cancelled.
Managed WebSocket compression is disabled to avoid an asynchronous compression
step between this check and the uncompressed transport write. The aiohttp 3.9.0,
3.11.12, 3.12.15 and 3.14.5 implementations write an uncompressed frame before their
first network-drain suspension; aiohttp does not expose a public atomic
authorization-and-write API, so this boundary must be reverified for new
transport implementations. Information already committed to the transport or
its buffers cannot be recalled. Dropped responses are not retried.

After a committed credential revocation, user disablement or deletion, or
effective permission change, affected managed connections are invalidated,
subscriptions are cleared and connections are closed. Permission grants also
require reconnecting; changes that do not alter a credential's effective
permissions do not. A centralized timer closes idle expired sessions and tokens.
Each managed connection may have at most 128 pending event deliveries. A
connection exceeding that limit is closed rather than silently losing events;
the limit counts deliveries, not payload bytes. Security closures and recovery
outcomes are audited without raw credentials. In-flight requests are cancelled
on invalidation when possible, but completed side effects cannot be undone.
HTTP requests have their own authorization checks and are not cancelled
retroactively.
Managed WebSockets also enforce configurable tracked-connection, handshake-time
and serialized outbound-message limits. These do not bound payload memory before
serialization; see :doc:`CONFIGURE` for defaults and residual risks.
Authentication attempts are limited to 30 per source per minute and four
concurrent verifications, sharing bounded in-memory state with HTTP login.
Successful attempts count too. A transport without a peer address can cause
clients to share a limit; limits reset on restart.

The separate TypeScript client is unchanged: future browser integration should
rely on the upgrade cookie and send ``hello`` without reading it. Token clients
may send ``data.token``; both should tolerate additive ``data.auth`` metadata,
redacted request echoes and servers without the new operation. Treat a failed
``hello`` as an authentication failure, do not retry with weaker credentials,
and avoid uncontrolled retries. On reconnect send the configured authentication
method again, clear stale identity metadata, and use the fresh response before
making presentation decisions.

Server-side authorization and external operation matrix
-------------------------------------------------------

The following policy applies when managed mode is selected. ``AuthManager`` revalidates the credential
and resolves current permissions from runtime state for each new request; a token is limited to
its assigned capabilities intersected with its owner's current permissions.
An interactive administrator is unrestricted, but an administrator-owned
token is never an administrator, even when assigned every capability.
Authorization failures are audited without request payloads or credentials.

The capability registry contains ``state.read``, ``state.write``, ``event.listen``, ``event.fire``,
``service.call``, ``logs.read`` (including audit logs), and the reserved
``auth.manage``. The latter does not itself expose remote administration.
Policy classifications are public, authenticated, capability-protected or
administrator-only. Unclassified managed operations default to administrator.

=============================== ============================================
External operation              Managed policy
=============================== ============================================
``/livez``, ``/readyz``         Public overall status; details administrator
Login, CSRF, logout             Public flow, with its authentication/CSRF checks
Managed identity                Authenticated
Stream ``auth_manage``          Operation-specific; see below
Static assets and AUI redirect  Public, except explicitly authenticated assets
Dashboard pages/discovery       Administrator
REST ``/api/appdaemon``         Authenticated
REST state and namespace reads  ``state.read``
Stream ``get_state``            ``state.read``
Stream ``listen_state``         ``state.read``; delivery also requires it
Stream ordered state feed       ``state.read``; delivery also requires it
Stream ``listen_event``         ``event.listen``; explicit log event: ``logs.read``
Stream cancel subscriptions     Authenticated
REST/stream log retrieval       ``logs.read``
Outbound log events             ``logs.read``
Outbound state changes          ``state.read``; state subscriptions only
Other outbound events           ``event.listen`` only for trusted classified
                                producers; otherwise administrator
Administrative events           Administrator, except classified log events
REST/stream service discovery   Administrator; see ``admin_services_v1`` for
                                managed capability-filtered discovery
REST/stream service invocation  ``service.call`` and service-specific policy;
                                unclassified services require administrator
REST/stream event firing        Administrator
Admin stream state mutations    ``state.write``; see ``admin_mutations_v1``
Admin stream ordinary events    ``event.fire``; see ``admin_mutations_v1``
Extension discovery             Administrator
App endpoints and routes        Administrator by default; trusted registration
                                may specify another policy
Extension executable endpoints  Administrator by default; trusted registration
                                may specify another policy
Other/unclassified HTTP routes  Administrator
Unclassified stream calls       Administrator
WebSocket handshake             ``hello`` selects authentication as above
SockJS and Socket.IO            Legacy only; existing legacy policy
=============================== ============================================

Policies for existing legacy operations preserve anonymous and shared-password
behavior, including existing app and extension endpoints. Python apps and
internal service calls remain trusted. ``service.call`` alone does not permit
an unclassified service: generic state-changing, event-firing and administrative
services are not assumed safe based on their names.

Trusted code may explicitly register a service policy:

.. code-block:: python

    from appdaemon.authorization import capabilities

    self.register_service("example/read", self.read_service)
    self.set_external_service_policy("example/read", capabilities("state.read"))

All externally invoked services additionally require ``service.call``.
Use ``ADMINISTRATOR`` for an administrator-only service or ``PUBLIC`` as the
additional policy to require only ``service.call``. Policies are attached to a
specific registration and must be reassigned after replacement. A managed
external request without administrator authority, including a scoped token
owned by an administrator, cannot override the registered service namespace
using a ``namespace`` payload field; administrators and trusted internal
service calls retain this capability. Apps may use
``set_external_endpoint_policy(handle, policy, route=True)`` for a web route,
or omit ``route=True`` for an API endpoint. An explicit ``PUBLIC`` policy permits
anonymous managed access; invalid supplied managed credentials still fail.

Managed streams advertising ``admin_services_v1`` accept ``get_services``
with ``{"admin_v1": true}``. Administrators see registered services; other
identities see only services they can currently invoke. Each item contains
``namespace``, ``domain``, ``service`` and ``can_call``; Home Assistant
service metadata is included as ``metadata`` when available. Invocation uses
``call_service`` with ``admin_v1: true``, separate ``namespace``, ``domain``,
``service`` and object-valued ``data`` fields. Authorization is checked again
at invocation. ``__name`` is reserved and rejected; ``namespace`` retains its
documented namespace-override semantics and is subject to the restriction
above. Other parameters, including ``service``, are forwarded to the service.

The invocation response is an object containing ``outcome`` and ``result``.
``success`` means the callback completed, or Home Assistant acknowledged the
request; it does not mean a physical device reached a requested state. A
successful result can be JSON null. ``rejected`` indicates an explicit Home
Assistant rejection, while ``unknown`` indicates that plugin confirmation was
not available. Callback exceptions other than connection errors and timeouts
return ``failed`` and can follow side effects. Lost connections, timeouts and
unrepresentable responses also leave the outcome unknown. Clients must not
automatically retry service invocations. The original discovery and invocation
forms are unchanged.

Trusted apps, plugins, core code and extensions can register an exact general
event producer. Ordinary events, including externally fired events, do not gain
that classification merely by using the same name:

.. code-block:: python

    producer = self.register_external_event("doorbell", namespace="default")
    await producer.emit({"message": "pressed"})

The returned handle emits a local event through the normal internal event bus.
Plugins and core code can use ``AD.events.register_external_event(namespace,
event)``; extension contexts expose ``register_external_event(namespace,
event)``. Producers must ensure payloads are suitable for ``event.listen`` and
must not relabel events reflected from untrusted external sources. State, log,
known AppDaemon and plugin administrative lifecycle events, and wildcard types
cannot be registered as general events. New administrative event types must be
added to the reserved classification as they are introduced.
Filtering happens at outbound delivery; wildcard subscriptions cannot bypass
these rules.

HTTP returns 401 for missing or invalid authentication and 403 for insufficient
permissions. Managed stream authorization failures contain ``error_code`` of
``unauthorized`` or ``forbidden`` in the normal unsuccessful response.
``adctl`` reports permission denial with exit code 5. Client capability metadata
is advisory; server enforcement is authoritative.

Filtering does not provide entity- or namespace-level ACLs. An administrative
UI is not yet provided.

Authentication management
-------------------------

The ``auth_manage`` stream request uses operation-specific authorization:
global operations require a currently valid managed interactive administrator;
the explicitly listed personal operations also allow ordinary managed
interactive users for their own resources. Anonymous and legacy identities
and all access tokens (including tokens with ``auth.manage``) are denied.
Unknown operations default to administrator-only authorization.
The request's ``data`` is an object containing ``operation`` and the fields
below. ``user.get`` and ``group.get`` look up by name; their results contain
the immutable UUIDs required by mutations. UUIDs must be canonical lowercase
strings. A missing, malformed or deleted target is rejected; names are never
resolved by a mutation. Capability identifiers remain capability IDs.
Successful responses use the standard stream
envelope and put the structured result in ``data``. Request echoes omit all
management data, including passwords.

This corrects the unreleased AppDaemon 5 management contract: clients that
previously sent ``username`` or ``group`` as mutation targets must first look
up the target, then send its ``id`` as ``user_id`` or ``group_id``. The
TypeScript stream client and Admin must be updated separately.
Managed ``hello`` advertises ``auth_management_uuid_v1`` in ``data.features``
when this UUID-addressed contract is supported. Before issuing a mutation of
an existing user or group, clients must require this feature, resolve any
name once to an ID, and send that ID. Do not retry against an older contract or
fall back to a name-based mutation. Older clients sending name-addressed
mutations to this server receive ``invalid_argument``.

For example, after resolving ``alice`` with ``user.get`` and reading the
returned ``data.id``, update that exact user with:

.. code-block:: json

   {"request_type":"auth_manage","request_id":"2","data":{"operation":"user.update","user_id":"11111111-1111-4111-8111-111111111111","display_name":"Alice"}}

.. code-block:: text

   operation                Additional fields                     Result
   user.list                none                                  Array of users
   user.get                 username                              User
   user.create              username, display_name, password      User
                            (string or null), optional force
   user.update              user_id, display_name                 User
   user.rename              user_id, new_username                 User
   user.enable              user_id                               User
   user.disable             user_id                               User
   user.delete              user_id                               {"deleted": user_id}
   capability.list          none                                  Capability array
   group.list               none                                  Group array
   group.get                group                                 Group
   group.create             group, description                    Group
   group.update             group_id, description                 Group
   group.rename             group_id, new_name                    Group
   group.delete             group_id                              {"deleted": group_id}
   group.capability.add     group_id, capability                  Group
   group.capability.remove  group_id, capability                  Group
   user.group.add           user_id, group_id                     User
   user.group.remove        user_id, group_id                     User
   password_policy.get      none                                  Password policy object

The following operations are additional global administrator operations.
Token and session IDs are stable non-secret identifiers, not credentials.

.. code-block:: text

   operation                Additional fields                     Result
   token.list               optional username                     Token array
   token.get                token_id                              Token
   token.create             user_id, name, capabilities,          {"token": Token, "credential": string}
                            optional expires_at
   token.update             token_id, name                        Token
   token.capabilities.set   token_id, capabilities                Token
   token.expiration.set     token_id, expires_at                   Token
   token.revoke             token_id                              Token
   session.list             optional username                     Session array
   session.get              session_id                            Session
   session.revoke           session_id                            {"revoked": session_id}
   session.revoke_all       user_id                               {"revoked": count}
   password.reset           user_id, new_password, optional force  {"reset": user_id}

Personal operations derive ownership from the authenticated session and reject
``username`` and ``user_id`` fields. They never accept an owner supplied by
the client.

.. code-block:: text

   operation                       Additional fields              Result
   account.get                     none                           User, current_session_id, password_policy
   self.password_policy.get        none                           Password policy
   self.token.list                 none                           Token array
   self.token.get                  token_id                       Token
   self.token.create               name, capabilities,            {"token": Token, "credential": string}
                                   optional expires_at
   self.token.update               token_id, name                 Token
   self.token.capabilities.set     token_id, capabilities         Token
   self.token.expiration.set       token_id, expires_at           Token
   self.token.revoke               token_id                       Token
   self.session.list               none                           Session array
   self.session.get                session_id                     Session
   self.session.revoke             session_id                     {"revoked": session_id}
   self.session.revoke_all         none                           {"revoked": count}
   self.session.revoke_others      none                           {"revoked": count}
   self.password.change            current_password, new_password, {"changed": true}
                                   optional force

Token metadata includes ``id``, ``user_id``, ``username``, ``name``,
``created_at``, ``expires_at``, ``last_used_at``, ``revoked_at``,
``owner_enabled``, ``expired``, ``valid``, ``capabilities`` and
``effective_capabilities``. Expiration defaults to null (never); an explicit
expiration must be a future ISO 8601 timestamp with timezone. Setting it to
null removes a future deadline. Expired and revoked tokens cannot be revived.
Capabilities must be an explicit array and cannot exceed the owner's
permissions; a token's effective capabilities are always intersected with
the owner's current permissions, including for administrator-owned tokens.
An empty capability array creates an identity-only token: it can authenticate
and request ``get_auth_context``, but cannot perform capability-protected or
interactive-only operations. Capabilities already assigned to an existing
administrator-owned token may become effective after upgrading; review token
assignments before upgrading.
Creation alone returns the raw credential. If that response is lost, inspect
the tokens, revoke the unknown credential and create a replacement.

Session metadata includes ``id``, ``user_id``, ``username``, ``created_at``,
``last_activity_at``, ``expires_at``, ``idle_expires_at``, ``revoked_at``,
``expired``, ``owner_enabled``, ``valid`` and ``current``. Null deadlines
indicate no corresponding timeout. These are stored session records, not a
list of connected clients. Neither session credentials nor token or password
hashes are returned.

Personal password changes require the current password. Only administrators
may use ``force`` to override strength policy; administrative reset does not
require the old password. Both revoke interactive sessions without revoking
independently issued tokens. A password change, reset, or session revocation
that invalidates the requesting session can close the connection before its
response. Reauthenticate and verify the resulting state; a disconnect alone
does not prove success, and clients must not automatically retry the mutation.

A user has ``id``, ``username``, ``display_name``, ``enabled``,
``has_password``, ``is_administrator``, ``groups`` (objects with ``id``,
``name``, ``is_system``), ``capabilities``, ``created_at``, ``modified_at``
and nullable ``last_login_at``. Effective capabilities are empty for a
disabled user. A group has ``id``, ``name``, ``description``, ``is_system``,
``is_administrators``, ``capabilities``, ``users`` (usernames) and
``created_at``. Catalog entries have ``id``, ``name`` and ``description``.
Usernames and group names are stored exactly as supplied: no Unicode or case
normalization is performed, and equality and uniqueness are case-sensitive.
Names must be nonempty, at most 255 characters, and have no surrounding
whitespace. Database uniqueness constraints atomically reject collisions.
Renaming does not recreate records or change UUIDs, credentials, memberships,
status or capabilities. After a successful username rename the old name
cannot authenticate that user, including a login racing with the rename; it
may later be assigned to another user. Built-in groups cannot be renamed.
Rename audit events record the immutable target ID and old and new names;
managed actor metadata includes the actor UUID and name snapshots.
The policy contains ``enabled``, ``min_length``, ``max_length`` and
``reject_common_passwords``. Timestamps are ISO 8601 strings.

``password: null`` explicitly creates a token-only account. A password is
never returned; ``force`` overrides strength checks only, not the non-empty
and technical size requirements. Only registered capabilities can be
assigned. Built-in groups cannot be edited or deleted; the last enabled,
password-bearing interactive administrator cannot be disabled, deleted or
removed from Administrators. Mutations publish committed runtime state and
invalidate affected connections.
The usual management error codes include ``invalid_argument`` for malformed
names or UUIDs, ``not_found`` for deleted targets, ``conflict`` for duplicate
names, ``protected_resource`` for built-in groups and administrator
safeguards, and ``forbidden`` for insufficient authority. A lost connection
during a rename leaves its outcome uncertain; reconnect and inspect the
target by UUID rather than automatically retrying.

Errors use the standard unsuccessful response with ``error_code`` such as
``unauthorized``, ``forbidden``, ``invalid_argument``, ``not_found``,
``conflict``, ``protected_resource``, ``rate_limited``, ``unavailable`` or ``internal_error``.
Successful mutations and rejected operations are audited without secrets.

The Python Stream client exposes ``UnsupportedOperationError`` (a
``RemoteOperationError`` with code ``unsupported_operation``) for a
structured unsupported-operation response or the legacy Stream protocol's
exact ``unavailable request`` response. Other structured server errors retain
their codes; a server-side ``unavailable`` error is not treated as an
unsupported operation. Authentication, permission, transport and timeout
errors remain distinct. Older servers without identity discovery do not supply
identity or capability metadata.

Stream protocol versioning
--------------------------

The existing wire protocol is designated version 1. Protocol versions are
monotonically increasing integers, independent of AppDaemon release versions
and stream client library versions. Clients may assume version 1 for older
AppDaemon releases that do not report ``stream_version``.

Backward-compatible enhancements, bug fixes, performance improvements, and
new optional fields or request types do not require a version increment.
Incompatible changes to the established wire protocol require an increment.
Before introducing a future incompatible version, an explicit negotiation or
equivalent compatibility mechanism must be designed to protect legacy
clients, particularly those that do not inspect protocol versions. Optional
protocol negotiation is not currently implemented.

Admin state and event mutations
-------------------------------

Managed WebSocket servers advertise ``admin_mutations_v1``. Clients must
feature-detect it; these requests are unavailable to legacy principals.
Existing ``fire_event`` remains administrator-only and unchanged.

``admin_mutation_targets`` requires ``state.read``; ``admin_event_targets``
requires ``event.listen``. Both return ``{"namespaces": [...]}``, with each
entry containing ``name``, ``plugin_backed``, ``state_write``,
``state_remove`` and ``event_fire``. Support can change, so the server checks
again on every mutation. Local namespaces support all three operations except
the reserved ``admin`` and ``rules`` namespaces. The built-in Home Assistant
plugin supports state writes; plugin removal and event firing, and operations
for other plugins, are unavailable because their current APIs cannot reliably
acknowledge failure. This does not change existing plugin APIs.
The event-target response also includes ``reserved_events``; event types
beginning with ``__AD_`` are reserved as well.

``admin_set_state`` requires ``state.write`` and accepts ``namespace``,
``entity_id``, ``state`` (any JSON value), ``attributes`` (an object),
``mode`` (``merge`` or ``replace``), ``create`` (boolean), and ``expected``.
For creation, ``expected`` is null and ``create`` is true; for an update,
``expected`` is the complete previously observed entity and ``create`` is
false. Merge updates only supplied top-level attribute keys; replace removes
omitted keys, including when the supplied object is empty.
``admin_remove_state`` also requires ``state.write`` and takes ``namespace``,
``entity_id`` and the complete ``expected`` entity. An entity ID is
``domain.entity``, with alphanumeric/underscore domain and
alphanumeric/underscore/hyphen entity. A changed or missing entity produces
``error_code: conflict``. Local operations compare and update without yielding
to another event-loop task. Home Assistant does not offer an atomic
compare-and-set; changes arriving after the comparison can be overwritten.

``admin_fire_event`` requires ``event.fire`` and accepts ``namespace``,
``event`` and optional object ``data``. Administrative, internal and
``state_changed`` events are prohibited. The ordinary event is published as
a classified event, so authorized ``event.listen`` subscribers can receive it.

Successful requests return ``{"accepted": true}``, not an optimistic state
snapshot; clients should observe the ordered state feed. A transport failure,
timeout, malformed acknowledgment or ``outcome_unknown`` error does not prove
whether the operation occurred. Clients must not automatically retry these
mutations. Scoped tokens are checked using their current effective
capabilities, and failed authorization is audited.

listen_state
------------

Requires a namespace key. * wildcard supported at the end of the string
Requires an entity_id key. * wildcard supported at the end of the string

Ordered state feed
------------------

Managed WebSocket servers advertise ``ordered_state_feed_v1`` in the
``hello`` feature array. It is not available on legacy WebSocket, Socket.IO,
or SockJS streams. Clients must check the feature before using these requests;
older servers and existing operations are unchanged. The feed requires
``state.read`` for subscription, cancellation, and delivery; it does not
require ``event.listen`` or administrator privileges.

Send ``listen_state_feed`` with a nonempty string ``request_id`` and empty
``data``. The success response contains ``data.handle``, ``data.epoch``,
``data.revision``, and ``data.state``. The state is a mapping of namespace to
entity ID to the complete entity state. It is a point-in-time snapshot. The
opaque epoch identifies the running state registry; revisions are nonnegative,
monotonically increasing integers within that epoch. Clients must support the
integer range they receive and discard an epoch's cursor on server restart.

For example, the request and response can be:

.. code-block:: json

    {"request_type": "listen_state_feed", "request_id": "feed-1", "data": {}}

    {"response_type": "listen_state_feed", "response_id": "feed-1",
     "response_success": true,
     "data": {"handle": "handle-1", "epoch": "epoch-1", "revision": 42,
              "state": {"default": {"sensor.example": {"state": "on"}}}},
     "request": {"request_type": "listen_state_feed", "request_id": "feed-1", "data": {}}}

Each later change is delivered after the snapshot response, with
``response_type: "state_feed_update"`` and the subscription's original
``response_id``. Its ``data`` contains ``handle``, ``epoch``, ``revision``,
``kind``, and ``namespace``. Kinds are:

* ``namespace``: ``value`` replaces the complete namespace contents, including
  when the namespace is first created.
* ``namespace_removed``: remove the namespace and all its entities.
* ``upsert``: replace ``entity_id`` in the namespace with ``value``.
* ``removed``: remove ``entity_id`` from the namespace.

An example change:

.. code-block:: json

    {"response_type": "state_feed_update", "response_id": "feed-1",
     "data": {"handle": "handle-1", "epoch": "epoch-1", "revision": 43,
              "kind": "upsert", "namespace": "default",
              "entity_id": "sensor.example", "value": {"state": "off"}}}

Apply changes in revision order. Each subscription receives every change after
its snapshot, so the first revision must equal the snapshot revision plus one
and each subsequent revision must increase by exactly one. A different epoch,
duplicate, unexpected revision, unknown kind, or invalid message requires the
client to discard the feed and establish a new snapshot. Never infer
consistency from timestamps or from the older ``listen_state`` operations.
The feed covers changes through supported state mutation paths, including
plugin initialization, replacement and refresh. As documented for
``get_state(copy=False)``, live internal references are read-only; unsupported
direct mutation of them is outside these guarantees.

Subscriptions are independent, including overlapping subscriptions on the
same connection. A connection is limited to 16 subscriptions. Each has a
queue limited to 128 changes and 4 MiB of serialized change payload; a single
larger change also exceeds the limit. The regular managed stream outbound
message limit applies to snapshots and changes. Overflow, serialization
failure or inability to deliver a feed closes the connection with WebSocket
code 1013 and reason ``state_feed_resync`` when possible. A transport failure
may instead appear as an ordinary disconnect. In either case discard all
connection subscriptions and resubscribe for a new snapshot; the server does
not retain history or resume a cursor across connections.

Send ``cancel_state_feed`` with ``data: {"handle": "<handle>"}`` to cancel
one subscription. A change already being sent may arrive before the
cancellation acknowledgement. Disconnect, authorization loss, expiration and
shutdown remove subscriptions. The server checks authorization again before
delivery. State producers do not wait for client network delivery.

listen_event
------------

Requires a namespace key. * wildcard supported at the end of the string.
Requires an event key. * wildcard supported at the end of the string.

Subscription delivery
---------------------

Each independently registered matching subscription receives its own
notification, even when other subscriptions on the same connection also
match. The notification's ``response_id`` is the ``request_id`` of that
subscription's ``listen_state`` or ``listen_event`` request, or null if no
``request_id`` was supplied. State notifications use
``response_type: "state_changed"``; event notifications use
``response_type: "event"``. State changes are delivered only to matching
state subscriptions, not to event subscriptions, even when an event
subscription specifies ``*`` or ``state_changed``.

Namespace, entity and event patterns support a trailing ``*`` as a prefix
wildcard, including ``*`` on its own. Canceling a subscription prevents
subsequent deliveries to it; a notification already being sent may still
arrive. Disconnecting removes that connection's subscriptions.

get_state
---------

Requires no parameters. Returns all states in AppDaemon

call_service:
-------------

requires namespace, domain, service
optionally, data can be provided for service data.
