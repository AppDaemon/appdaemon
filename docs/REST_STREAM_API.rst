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
      "data": {"version": "5.0.0", "stream_version": 1},
      "request": {
        "request_type": "hello",
        "request_id": "hello-1"
      }
    }

The application version shown is an example. Successful and failed ``hello``
responses include only the request type and optional request ID in ``request``.
Clients must not rely on the server echoing the handshake data.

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

    {"auth": {"principal": "user:example", "user_id": "user-id",
              "username": "example", "display_name": "Example",
              "auth_method": "access_token", "is_administrator": false,
              "capabilities": ["state.read"]}}

This object appears inside the normal ``hello`` response's ``data`` alongside
``version`` and ``stream_version``. ``get_auth_context`` is an authenticated
request returning the same identity format, refreshed from the server. Token
capabilities are restricted to effective token privileges, including for
administrator-owned tokens. Metadata is advisory and does not enforce access.
Older servers may omit it or not support ``get_auth_context``.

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

The capability registry contains ``state.read``, ``event.listen``,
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
Static assets and AUI redirect  Public, except explicitly authenticated assets
Dashboard pages/discovery       Administrator
REST ``/api/appdaemon``         Authenticated
REST state and namespace reads  ``state.read``
Stream ``get_state``            ``state.read``
Stream ``listen_state``         ``state.read``; delivery also requires it
Stream ``listen_event``         ``event.listen``; explicit log event: ``logs.read``
Stream cancel subscriptions     Authenticated
REST/stream log retrieval       ``logs.read``
Outbound log events             ``logs.read``
Outbound state changes          ``state.read``; state subscriptions only
Other outbound events           ``event.listen`` only for trusted classified
                                producers; otherwise administrator
Administrative events           Administrator, except classified log events
REST/stream service discovery   Administrator
REST/stream service invocation  ``service.call`` and service-specific policy;
                                unclassified services require administrator
REST/stream event firing        Administrator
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
specific registration and must be reassigned after replacement. Apps may use
``set_external_endpoint_policy(handle, policy, route=True)`` for a web route,
or omit ``route=True`` for an API endpoint. An explicit ``PUBLIC`` policy permits
anonymous managed access; invalid supplied managed credentials still fail.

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

Filtering does not provide entity- or namespace-level ACLs. Remote
authentication management APIs and an administrative UI are not yet provided.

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

listen_state
------------

Requires a namespace key. * wildcard supported at the end of the string
Requires an entity_id key. * wildcard supported at the end of the string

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
