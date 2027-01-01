..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Sessions
========

Coherence uses the concept of a `Session` to manage a set of related Coherence resources,
such as maps and/or caches. When using the Coherence Python Client, a `Session` connects to a specific
gRPC endpoint and uses a specific serialization format to marshal requests and responses.
This means that different sessions using different serializers may connect to the same server endpoint. Typically,
for efficiency the client and server would be configured to use matching serialization formats to avoid
deserialization of data on the server, but this does not have to be the case. If the server is using a different
serializer for the server-side caches, it must be able to deserialize the client's requests, so there must be
a serializer configured on the server to match that used by the client.

JSON is the default. See :ref:`native-pof` for the experimental POF subset.
For queue, deque and topic examples and service availability, see :doc:`messaging`.

A `Session` is constructed using an `Options` instance, or a generic object with the same keys and values.

Session options include the following.

    - `ser_format` - the serialization format, either ``json`` (default) or ``pof``.
    - `pof_context` - optional ``PofContext`` with classic or inherited portable class registrations for a POF session.
    - `scope` - the server cache factory scope. The default is the empty string.
    - `address` - the address of the Coherence gRPC proxy.  This defaults to `localhost:1408`.
    - `request_timeout_seconds` - the gRPC request timeout in seconds.  This defaults to `30.0`.
    - `channel_options` - per-request gRPC channel options.
    - `tls_options` - options related to the configuration of TLS.

        - `enabled` - determines if TLS is enabled or not.  This defaults to `false` (NOTE: assumes `true` if all three `COHERENCE_TLS_*` (see subsequent bullets) environment variables are defined)
        - `ca_cert_path` - the path to the CA certificate.  This may be configured using the environment variable `COHERENCE_TLS_CERTS_PATH`
        - `client_cert_path` - the path to the client certificate. This may be configured with the environment variable `COHERENCE_TLS_CLIENT_CERT`
        - `client_key_path` - the path to the client certificate key. This may be configured with the environment variable `COHERENCE_TLS_CLIENT_KEY`

.. code-block:: python

    from coherence import NamedCache, Session
    import asyncio

       # create a new Session to the Coherence server
        session: Session = await Session.create()

This is the simplest invocation which assumes the following defaults:
    - `address` is `localhost:1408`
    - `request_timeout_seconds` is `30.0`
    - `tls_options` is `disabled`

To use values other than the default, create a new `Options` instance, configure as desired,
and pass it to the constructor of the `Session`:

.. code-block:: python

    from coherence import NamedCache, Session
    import asyncio

       # create a new Session to the Coherence server
        addr: str = 'example.com:4444'
        opt: Options = Options(addr, default_scope, default_request_timeout, default_format)
        session: Session = await Session.create(opt)

It's also possible to control the default address the session will bind to by providing
an address via the `COHERENCE_SERVER_ADDRESS` environment variable.  The format of the value would
be the same as if you configured it programmatically as the above example shows. The default timeout
can also be configured using `COHERENCE_CLIENT_REQUEST_TIMEOUT` environment variable.

Once the session has been constructed, it will now be possible to create maps and caches.


Readiness and reconnect
-----------------------

``Options(ready_timeout_seconds=5)`` gives a cache operation up to five seconds
for admission while the connection is unavailable. CacheService v1 shares this
budget with restoration of its cache stream and subscription acknowledgements.
The request timeout applies separately after admission. A surrounding
``asyncio.timeout`` can bound the whole application operation; bundlers and other
APIs with a documented overall deadline retain that deadline.

The default readiness timeout is zero. Zero or negative values select fail-fast
operation: v0 surfaces the gRPC connection error, and v1 raises
``ConnectionError`` when both its cache stream and connection are unavailable.
A connected v1 handle still waits for cache-stream repair acknowledgements,
bounded by the request timeout. This is not an application retry policy. For compatibility, ``Session.is_ready()`` returns
``True`` for an open fail-fast session even during an outage; it is not a probe
of server availability. Positive-readiness sessions report channel readiness,
which does not by itself prove that every cache's subscriptions are restored.
The channel gate opens before ``CONNECTED`` and ``RECONNECTED`` callbacks run,
so they can make cache calls. V1 calls still await subscription recovery when
readiness is enabled; lifecycle notifications alone are not an ACK barrier.

Concurrent waiters have independent deadlines and cancellation. Cancelling a
cache call before admission does not dispatch it; closing the session wakes its
waiters with an error. A connection can still fail after admission. An error
following dispatch does not prove that a mutation failed to commit, and the
client does not replay it.

Retained cache handles recover their subscriptions when the connection returns.
Removed listener registrations stay removed. Event-based near readers clear and
bypass cached values across a subscription gap, and admit new fills only after
their subscription acknowledgements. Recovery is not a snapshot or replay of
missed events. ``session_disconnect_seconds`` independently limits the total
outage before the session closes.

The reconnect regression interrupts owned TCP connections while preserving the
server, including end-to-end mutual TLS. It covers both cache protocols, retained
handles, listener recovery, cancellation, close, fail-fast behavior and reuse.
Changed-endpoint discovery and server shutdown behavior are separate contracts.
