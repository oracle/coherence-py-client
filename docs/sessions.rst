..
   Copyright (c) 2022, 2027, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Sessions
========

Coherence uses the concept of a `Session` to manage a set of related Coherence resources,
such as maps and/or caches. By default, a `Session` connects to a specific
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


Selecting the session transport
-------------------------------

A session uses one transport for its lifetime. Omitting ``transport`` and selecting
``Transport.GRPC`` are equivalent. Different sessions in the same process can use
different transports. The client never changes providers on a connection failure.

The experimental native Extend profile connects to a POF proxy. For an
isolated test on numeric loopback, specify the proxy port and opt into
plaintext explicitly. Use TLS for remote proxies.

.. code-block:: python

    from coherence import ExtendOptions, NamedCache, Options, Session, Transport

    async def example(proxy_port: int) -> None:
        options = Options(
            transport=Transport.EXTEND,
            extend=ExtendOptions(port=proxy_port, plaintext=True),
            ser_format="pof",
        )
        session = await Session.create(options)
        try:
            cache: NamedCache[str, str] = await session.get_cache("example")
            previous = await cache.put("key", "value")
            result = await cache.lookup("key")
            if result.present:
                print(previous, result.value)
            await cache.release()
        finally:
            await session.close()

Use ``await Session.create(options)`` to negotiate Messaging 3, CacheService 2 or 1
and NamedCache 13 through 10. The synchronous constructor remains gRPC-only. Extend takes a
snapshot of the optional ``pof_context`` at connection time and uses the existing
POF key and value codecs. Supply application keys without routing decorations. A custom gRPC
address, channel options, gRPC TLS settings, expiry qualifications or
non-default gRPC readiness and reconnect settings conflict with this profile.
gRPC address, readiness and disconnect environment variables have no effect
on Extend.

.. _extend-tracing:

Tracing native cache calls
~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``extend_trace`` inside an async task to pass an existing W3C parent to Java.
Supply the version 00 ``traceparent`` from your instrumentation and, optionally,
its ``tracestate``. Only those two fields travel with the request. Python
creates no spans and requires no tracing library.

.. code-block:: python

    from coherence import extend_trace

    async def write_order(session, parent, state=""):
        with extend_trace(parent, state):
            cache = await session.get_cache("orders")
            await cache.put("order-9", "shipped")
        return await cache.get("order-9")

The previous context returns when the block exits, including on cancellation.
Nested ``with extend_trace(""):`` suppresses propagation. Child tasks inherit the
context at creation. Invalid fields raise a local error. Use a nonzero trace
ID and parent ID, lower-case hexadecimal, and at most 32 state members and
512 ASCII characters. Baggage and gRPC metadata stay out of these fields.

* CacheService 2 carries context on ensure and destroy. NamedCache 12
  carries it on individual operations, including listener changes and query
  fragments. A query keeps its original parent for transfer continuations.
  Traced bundler calls use individual requests to preserve caller identity.
* Each connection negotiates the two versions independently. Older protocols
  omit the corresponding field. Inspect ``session.capabilities.extend_cache_service_version``
  and ``extend_named_cache_version`` after a connection change. Java needs
  tracing configured to record spans.
* ``event.extend_trace`` on a map or projected event returns a
  ``(traceparent, tracestate)`` pair, with an empty string for absent state,
  or ``None`` without a valid native parent. Treat it as remote metadata.
  Callback tasks and automatic listener restoration start without a caller
  parent. Neither a reply nor an event installs its trace on subsequent calls.

This scope leaves gRPC, discovery, channel setup and Topics unchanged.

Discovery and proxy identity
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Set ``cluster`` and ``proxy_service`` to look up a proxy through the cluster
NameService. The following example looks up ``tenant:SecureProxy``. Specify the
scope once, either in ``Options.scope`` or as a prefix on the service name.

.. code-block:: python

    from coherence import ExtendOptions, ExtendTLS, Options, Transport

    tls = ExtendTLS(
        server_name="extend.example.com",
        ca_file="/path/to/ca.pem",
        cert_file="/path/to/client.pem",
        key_file="/path/to/client.key",
    )
    options = Options(
        transport=Transport.EXTEND,
        ser_format="pof",
        scope="tenant",
        extend=ExtendOptions(
            host="directory.example.com", port=7574,
            cluster="orders", proxy_service="SecureProxy", tls=tls,
        ),
    )

For direct TLS, omit ``cluster`` and give the proxy host and port. The proxy
service name is optional on a direct connection without a scope. Omit
``ca_file`` for system trust. Omit both client files if the proxy does not
require mutual TLS. Use an unencrypted PEM key with appropriate file permissions.
The configured TLS name and trust settings stay fixed through discovery,
redirection and reconnection. A proxy can supply one ordered redirect list of
up to 32 targets. Only a TCP connection failure permits trying another target.
Plaintext requires a numeric loopback address at every hop.

NameService v1 lookup uses a temporary **cleartext** connection on subport 3.
Specify the ordinary cluster port (1 through 65534). A direct proxy without
a subport can also use port 65535. Use discovery only on a trusted network.
Lookup carries the cluster and service
names and never receives the client certificate or application token. Use
direct TLS when discovery metadata must remain private.

A deployment with a matching identity asserter can supply an opaque, pre-encoded
``identity_token`` (1 byte to 8 MiB) in ``ExtendOptions``. It travels only over
verified proxy TLS at connection and channel establishment. Treat this value as
a secret. The client has no token issuer, renewal or anonymous retry. The stock
CE 26.10 test proxy accepts mutual TLS and rejects the test application Subject.
Check acceptance with the target deployment before relying on application identity.

Cache handles and recovery
~~~~~~~~~~~~~~~~~~~~~~~~~~

Inspect ``session.transport`` and ``session.capabilities`` for the selected
provider and its protocol versions. ``session.capabilities.supports("put")``
checks adapter support for a Python cache method. Support still depends on the
arguments, deployment and storage configuration. On Extend, ``extend_endpoint``
and ``extend_generation`` identify the current proxy and connection. A closed
or disconnected session reports an empty operation set and no endpoint or
generation. ``session.is_ready()`` indicates a negotiated cache service.
It cannot detect a silent peer failure or guarantee storage availability.

* ``get_cache`` and ``get_map`` share a handle by name within one session.
  Reuse requires matching cache options. A second session owns separate handles.
* ``lookup`` returns a ``ReadResult`` in one service operation on either provider,
  bypassing any near cache. A stored null has ``present=True`` and
  ``value=None``. Extend implements ``get``, ``lookup``, ``get_or_default``
  and ``contains_key`` with a singleton GetAll. Only an absent entry selects
  the default.
* ``put`` and ``remove`` request the previous value in the mutation itself. Both absence and a
  previous null return ``None``.
* ``release`` ends local use of all aliases. It sends a one-way close for a
  live channel and never reconnects just to close a channel.
  Reacquisition opens a new handle. Releasing a stale handle again has no
  effect. Session close retires its handles and leaves the stored data intact.
  Session close and local release emit ``CLOSED`` and ``RELEASED`` respectively.
* ``truncate`` clears the data and emits a lifecycle notification without
  sending one delete per entry. ``destroy`` removes the backing cache.
  Both affect other clients. Direct gRPC channel access raises
  ``OperationNotSupportedError`` locally.

Concurrent calls share a queue with one active exchange. Each session admits
up to 64 calls and 32 MiB of frozen operands, including the active call.
Exceeding either limit raises ``BufferError``. Frames are limited to 16 MiB.
A request shares its deadline across queuing, discovery, connection setup,
channel acquisition and wire exchanges. The configured request timeout or
``request_timeout`` override is capped at ten seconds for this profile.
Cancellation before dispatch sends nothing. A failed exchange after dispatch
retires the connection. A lost or invalid write confirmation raises
``WriteOutcomeUnknown``. Cancellation remains ``asyncio.CancelledError`` with
that uncertainty as its cause. Check authoritative state before deciding
whether another write is safe.

When a call observes connection loss it fails and emits ``DISCONNECTED``.
The client never replays that operation. A later call can establish a fresh
connection, repeating discovery when configured. ``RECONNECTED`` marks a new
service connection. Unreleased handles open fresh channels on demand.
Caches with live subscriptions also initiate recovery in the background.
Check the view's own readiness before relying on its contents.

The stock CE 26.10 tests use local Java proxies with direct plaintext and
mutual TLS, scoped discovery, redirects and replacement after graceful and
abrupt proxy loss. Client publication remains separate.

Native Extend cache operations
------------------------------

Use matching POF registrations on the proxy, storage members and Python session.
The client sends controls in message POF and carries application keys and values
as framed POF binaries. The CE 26.10 tests use POF storage. JSON and mixed
serializer deployments have no native adapter here.

.. code-block:: python

    from coherence import pof
    from coherence.aggregator import Aggregators
    from coherence.extractor import Extractors
    from coherence.filter import Filters

    async def total(cache):
        await cache.put_all({"a": pof.Int64(7), "b": pof.Int64(9)})
        value = Extractors.identity()
        selected = Filters.greater(value, pof.Int64(0))
        return await cache.aggregate(Aggregators.long_sum(value), filter=selected)

All three NamedCache versions support these operations.

* ``size``, ``is_empty``, ``clear``, ``contains_value`` and ``contains_entry``
  supplement the single-key reads above. ``clear`` leaves the cache usable.
  ``contains_entry`` compares stored bytes with the serialized operand in
  one lookup. Preserve numeric widths across clients.
* ``get_all`` omits misses and returns a row for each present null.
  ``put_all`` captures key and value references, encodes all targets before
  any value, then queues the encoded request. Keep referenced objects stable
  during preparation. ``encoded()`` uses the same typed keys and handle
  lifetime for ``get``, ``get_all``, ``put``, ``put_all`` and ``put_if_absent``
  with owned ``PofFrame`` values.
* ``put_if_absent`` follows Java Map semantics and can replace a stored null.
  ``replace`` requires a present key. ``replace_mapping`` and ``remove_mapping``
  test presence and server equality in the same entry operation. A missing key
  cannot satisfy a remove with a null operand. Use ``lookup`` or an encoded
  read when the distinction between missing and null matters.
* Supply ``ttl`` as whole milliseconds through 2147483647. Zero requests the
  server default and -1 disables expiry. ``put`` and ``put_if_absent``
  inherit ``CacheOptions.default_expiry`` when omitted or ``None``.
  ``put_all`` takes its own TTL and defaults to zero. A single put uses the
  request expiry field. Conditional and bulk expiry use stock entry processors.
  The gRPC v1 expiry qualifications remain specific to gRPC.
* Use :ref:`read and write bundlers <cache-bundlers>` to combine concurrent
  calls. Both typed and encoded handles support them. Bundled puts inherit
  the handle default. Nonzero bundled expiry requires NamedCache 11 or later and
  the Java bulk expiry processor.
* Use POF filters, ``invoke``, ``invoke_all``, one-shot ``aggregate``,
  ``add_index`` and ``remove_index``. Unsupported controls fail locally.
  An explicit empty selection invokes no processors. An empty aggregate
  selection keeps the aggregator's own empty-input result. An omitted
  selection covers the entire cache. Index changes affect the backing cache.

For partition affinity, implement ``coherence.KeyAssociation`` on a registered
key and return the same stable POF key from ``get_associated_key()`` as Java
returns from ``getAssociatedKey()``. Returning ``None`` uses the full key.
The client supplies the integer routing decoration. Only that decoration is
removed for membership and duplicate checks, which use the entire serialized
application key. Two keys may share a partition and still identify distinct
entries.

Unrestricted ``keys`` queries and keys-only view images request a collection
of keys after listener acknowledgement where applicable. Explicit
``InKeySetFilter`` selections and dirty membership repairs request bounded
entries, because keys-only results can include absent keys on supported Java
releases. The client validates the complete key and value frames, then discards
values without application decoding. These selected value bytes count toward
the traversal limit. Full scans and rebuilt membership images transfer only keys.
On CE 14.1.1-0-29, ``InKeySetFilter`` can also discard an inner predicate that
does not implement Java's ``IndexAwareFilter``. Entry transfer establishes
presence but does not correct that separate legacy predicate behavior.
``entries`` and ``values`` request entries so the client can validate each key
before projecting a value. Each query checks for duplicate keys across
responses and rejects keys outside an explicit key selection.

Both settings of ``by_page`` use the proxy's ordinary transfer protocol.
Filtered ``invoke_all`` may also return multiple responses. The iterator
fetches the next response on demand, so other calls can use the session
between pages. Consume the stream to completion and handle errors even
after receiving rows. Call ``aclose()`` when leaving early. Earlier writes
may already have taken effect. A processor may omit a result row or return
null. Neither an early close nor a failed batch rolls back applied updates.

A traversal uses one deadline including consumer pauses. It allows at most
4096 responses, 128 MiB of reply bodies, 1048576 rows and 64 KiB per opaque
cookie. A repeated cookie, duplicate key or lost channel ends the traversal.
Cookies stay on the original connection and cache channel. These are weakly
consistent reads. Use ``entry_pages``, ``key_pages`` or ``value_pages``
to batch a single traversal. For :ref:`native-numbered-pages`, the
separate ``*_pager`` methods use ``LimitFilter`` on a pass-through POF
proxy. Neither mechanism provides a snapshot or resumable cursor.

Use ``entries_by`` or ``entries_ordered`` with explicit ``max_entries`` and
``max_bytes`` for local ordering after a complete read. Ties use ascending
serialized keys. Ordinary transfers do not accept comparators. ``reconcile``
returns matching rows in first-request order with the same explicit limits.
After an ambiguous write, check current state before deciding how to proceed.

Use ``await cache.is_ready()`` to ask a NamedCache 11 or 12 proxy about this cache.
For example, a service with no storage members returns ``False`` even when
``session.is_ready()`` is true. A lost response raises an exception.
On NamedCache 10 the client raises ``OperationNotSupportedError`` locally
and ordinary cache operations remain available.

The client offers versions 12 through 10 on each cache connection. A retained
handle uses the version selected after redirection or reconnection, even if
the channel number is reused. Check the current
``session.capabilities.extend_named_cache_version`` and
``session.capabilities.supports("is_ready")``. Cache readiness does not
qualify queue indexes, Topics or individual storage operations.

Maintained aggregates require NamedCache 13 plus registration ownership,
recovery and removal semantics.
:ref:`Native Extend queues <extend-queues>` require dedicated,
explicitly reserved POF caches with Java queue indexes.
:ref:`Native Extend Topics <extend-topics>` use separate
connections with their own protocol negotiation and lifetime.

Native Extend subscriptions
---------------------------

Use ``add_map_listener`` and ``remove_map_listener`` with a key, a POF filter
or no selector for all entries. The listener object owns its registrations.
Removing one selector leaves the other selectors active. Overlapping routes
deliver once per object on each incoming notification. Two identical messages
are still separate events.

.. code-block:: python

    from coherence.event import MapListener

    async def observe(cache):
        listener = MapListener().on_any(lambda event: print(event.key, event.type))
        await cache.add_map_listener(listener, "order-17")
        try:
            async with await cache.near() as reader:
                return await reader.get("order-17")
        finally:
            await cache.remove_map_listener(listener, "order-17")

Registration waits for the proxy's acknowledgement. Events can arrive while
registration is pending. The reader applies internal invalidations before it
queues user callbacks. A callback can await a cache operation. Keep synchronous
callbacks short. The per-cache worker accepts up to 1,024 pending notifications.
Overflow discards the backlog, retires the shared connection and starts recovery.
The native protocol has no separate synchronous registration flag.

Use ``MapListener(priming=True)`` for one key or an unconditional explicit key
set. The client installs the ordinary route first. A temporary connection per
key obtains the initial value using the same routing and identity configuration.
This preserves old values on ordinary updates and directs each refresh to the
requesting owner. Concurrent updates can interleave with priming. Recovery
refreshes only the remaining priming owners. A lite event can omit values.
``listen_projected`` delivers transformed payloads only to the selected routes.
All three NamedCache versions report synthetic, priming and expiry flags.

An idle subscription keeps the socket reader active. A lost connection or
a no-storage notification invalidates near entries and withdraws view images.
The client opens fresh channels and waits for acknowledgements before admitting
new fills. Only live routes return. Events during a gap can be lost. Recovery
does not replay writes or provide a durable event log. A clean remote cache
channel close retires the handle. Local ``release`` stops its listeners, readers
and views without destroying data. Reacquire the cache to start again.

* Use ``near()`` or ``encoded().near()`` for an independent reader. The default
  invalidates cached rows. Present and auto modes register keys on demand.
  Explicit listener-free mode allows stale hits until expiry. Attached
  ``NearCacheOptions`` support invalidate, present, auto and refresh modes.
  Legacy update mode is unsupported. Local writes fence fills before and after
  dispatch, even when confirmation is lost.
* Read-only ``view``, ``key_view``, ``projected_view`` and ``extracted_view``
  subscribe before scanning. They repair changed keys against the source,
  subject to the configured size and work limits. On truncate or recovery,
  ``await view.wait_ready()`` waits for a complete rebuilt image. A scan can
  overlap writes and provides no point-in-time snapshot.
* For :ref:`guarded writes <guarded-view-writes>`, open a full view with
  ``writable_view``, ``updating_view`` or ``proposed_view``. Each write
  checks that the same view generation is still writable before sending.
  Storage decides whether a key or current entry matches. The client
  checks a proposed value before submitting it. An unconfirmed write
  can have taken effect even if the view is rebuilding.

gRPC readiness and reconnect
----------------------------

``Options(ready_timeout_seconds=5)`` gives a cache operation up to five seconds
for admission while the connection is unavailable. This includes
``await cache.is_ready()``, which asks the server about cache readiness after
admission. A successful ``False`` response can mean the service has no storage
members. A connection or admission failure raises an exception.

CacheService v1 shares the admission budget between connection readiness,
cache-stream restoration and subscription acknowledgements.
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
