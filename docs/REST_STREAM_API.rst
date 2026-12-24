Stream Docs (High Level):
=========================

The stream provides a framework for JSON based requests and responses.

Requests are JSON objects that contain a "request_type" key.
Optionally "request_id" can be sent in order to track the response.
The "data" key is used for data to be sent to the request.

Request responses come with a "response_type" key equal to the request_type. If "request_id" was sent, "response_id" will be provided. "response_success" will be true or false. If false, "response_error" will be provided. Request responses include "request", which contains the original request. Successful responses include "data", which is an empty object when the request returned no data. If a non-null request_id is sent, a response message will always be generated, even if there is no data. Subscription updates use a different message structure.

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

``password``, ``cookie``, and a positive timeout in seconds may be passed to
the constructor. Password takes precedence when both credentials are given.
``client_name`` defaults to ``appdaemon-stream-client``. The client exposes
``server_version`` and ``stream_version`` after connecting. Server URLs may
include a reverse-proxy path, but not user information, query strings,
fragments, or semicolon path parameters, including percent-encoded forms. URL
validation cannot identify arbitrary secrets in otherwise valid path segments.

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
``ConnectionError``, ``AuthenticationError``, ``ProtocolError``, and
``TimeoutError``. Import them from ``appdaemon.stream_client``. They have no
CLI process-exit semantics.

hello
-----

Requires a client_name key
Accepts a password key with a plain text password
Accepts a cookie key with a browser authorization cookie
Will allow no password if none is set in AD config.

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
        "request_id": "hello-1",
        "data": {"client_name": "example"}
      }
    }

The application version shown is an example. Since the response echoes the
request, a password or cookie supplied in ``hello`` is also echoed; avoid
exposing these messages in logs.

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
feature or capability discovery may be introduced separately in the future;
neither negotiation nor discovery is currently implemented.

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
