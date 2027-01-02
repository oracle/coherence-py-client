..
   Copyright (c) 2027 Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Choosing a transport
====================

Keep gRPC for an existing application unless you need an Extend proxy.
Each session keeps its transport for life. You can open both kinds of
session in one process and migrate one cache at a time. Neither provider
switches to the other after a failure.

Native Extend is experimental in this source tree. Build a wheel from the
checkout and install that exact file in a fresh environment. Keep its
SHA-256 with the test results. The version alone cannot identify the build.
Both providers ship in one wheel with the same dependencies, including
gRPC. Native Extend uses asyncio TCP. Only the interoperability tests
require a local Java server.

.. code-block:: bash

    work=$(mktemp -d)
    poetry build --format wheel --output "$work/dist"
    python3 -m venv "$work/env"
    "$work/env/bin/python" -m pip install "$work/dist/"*.whl

Moving a POF cache
------------------

Configure the gRPC and Extend proxies to reach the same service, scope and
cache. Give the Extend proxy a POF serializer. Start with a disposable cache
and common scalar keys. For application records, supply matching
``pof_context`` registrations on both sessions and compatible type IDs,
field indexes and widths in Java. Each session takes its own snapshot of
the registrations.

.. code-block:: python

    from contextlib import AsyncExitStack
    from coherence import ExtendOptions, Options, Session, Transport, pof

    async def compare(grpc_address: str, local_extend_port: int) -> None:
        async with AsyncExitStack() as stack:
            grpc = await Session.create(
                Options(address=grpc_address, ser_format="pof")
            )
            stack.push_async_callback(grpc.close)
            native = await Session.create(Options(
                transport=Transport.EXTEND,
                ser_format="pof",
                extend=ExtendOptions(port=local_extend_port, plaintext=True),
            ))
            stack.push_async_callback(native.close)
            source = await grpc.get_cache("transport-test")
            target = await native.get_cache("transport-test")
            value = pof.Int64(9007199254740993)
            await source.put("sample", value)
            assert await target.get("sample") == value

The example uses loopback plaintext. See :doc:`sessions` for verified TLS,
client certificates, scoped discovery, request budgets and reconnection.
Keep the TLS authority fixed across redirects. The temporary Extend
NameService lookup uses cleartext and needs a trusted network.

Before switching writers, verify both reading directions and inspect the
stored values from Java. Equal-looking keys can have different encodings,
such as Integer 42 and Long 42. Check missing keys, mapped nulls and zeros
with ``lookup()``. For :doc:`POF evolution <pof-profile>`, make edits with
``with_changes()`` on the decoded object so unread fields survive. Sharing
a string entry with a JSON session does not establish that arbitrary JSON
objects have an equivalent POF representation.

Operation limits
----------------

Check ``session.capabilities`` after connection. Its operation names describe
the client adapter. The service, serializer and storage configuration can
impose further limits. A cache connection says nothing about the availability
of a topic or queue.

For separate client, protocol, local deployment policy and effective owner
evidence, see :ref:`effective-cache-capabilities`. Its optional guarded gRPC
path requires CacheService 4; ordinary connections retain their defaults.

.. list-table::
   :header-rows: 1
   :widths: 20 36 44

   * - Operation
     - gRPC
     - Native Extend
   * - Cache access
     - Default JSON or explicit POF. CacheService v1 or legacy v0.
     - Explicit POF. Messaging 3, CacheService 2 or 1 and NamedCache 13
       through 10. Cache-level readiness requires 11 or later.
   * - :ref:`Native trace context <extend-tracing>`
     - No effect on gRPC calls.
     - CacheService 2 for ensure and destroy. NamedCache 12 for cache
       requests and event context. Each version negotiates independently.
   * - Writes and processing
     - Single, bulk and conditional calls, processors and indexes.
       Check the deployment rules for v1 expiry.
     - Single, bulk and conditional calls, POF processors and indexes.
       Bulk and conditional expiry use Java processors.
   * - Queries and aggregation
     - One-shot aggregates and paging helpers. On eligible v1 deployments,
       CacheService 2 supports continuous aggregation and CacheService 3
       adds :ref:`ordered-query-pages`.
     - One-shot aggregates, bounded transfers, local ordering and
       :ref:`native-numbered-pages`. NamedCache 13 supports maintained POF
       count and long sum on eligible storage. No resumable cursor.
   * - Events and views
     - Listeners, near caches, read-only and guarded writable views.
     - Listeners, near caches, read-only and :ref:`guarded writable
       views <guarded-view-writes>`. Recovery can miss events.
   * - :ref:`Bundlers <cache-bundlers>`
     - Reads and confirmation-only writes. Calls with metadata run alone.
     - Reads and confirmation-only writes. Nonzero bundled expiry
       requires NamedCache 11 or later and the Java expiry processor. No RPC metadata.
   * - Queues
     - QueueService v1 for FIFO, deque and paged queues.
     - Declare each simple FIFO or deque and provision its POF index
       in Java. Verify expiry separately. No paged queues or queue readiness.
   * - Topics
     - TopicService v1 with separate service negotiation.
     - Separate TopicService 1 and NamedTopic 1 connections. Simple
       subscribers with explicit commits and selected heads. Position seek
       requires explicit deployment verification. No automatic commit.

For exact :doc:`messaging` constraints, qualify each service separately.
Equal queue or topic names alone do not prove a common backing structure
or interchangeable subscriber positions.

Release retires aliases of a handle within that session. Destroy acts on
shared remote state and can invalidate handles on both transports. Do not
retry a mutation merely because the response was lost. Even a cancelled
task can leave an applied change. For Extend, cancellation after dispatch
can carry ``WriteOutcomeUnknown`` as its cause. Use an independent reader
to reconcile the outcome before deciding whether to write again.

What the installed wheel tests cover
-------------------------------------

* The shared-cache test uses stock **CE 26.10 build 123790**, JDK 21,
  one POF storage member and separate IPv4 loopback ports. With v1 enabled
  and then disabled on fresh servers, the default gRPC JSON session and
  explicit gRPC POF session negotiate v1 and then v0. Native Extend uses
  the same 3/2/13 profile in both runs. The Java peer verifies both edits
  to an inherited portable object, including preservation of a middle class
  and nested fields unknown to Python.
* Separate readiness checks use CE 14.1.1-0-29 (NamedCache 10),
  14.1.2-0-10 (NamedCache 11), 15.1.1-0-6 (NamedCache 12) and 26.10
  (NamedCache 13). They cover unsupported, ready
  and no-storage behavior, cache reads and writes, and the three
  guarded view policies. CE 26.10 also covers direct POF property
  proposals, timed writes and recovery after a lost confirmation.
* CE 15.1.1-0-6 and 26.10 verify W3C propagation with an in-memory Java
  exporter. The peer follows the delivered event through storage to the
  originating write and checks the next untraced write independently.
* Maintained aggregation uses Count and LongSum with frozen definitions.
  Stock CE 26.10 covers Java remote Extend, Python native Extend and Python
  gRPC CacheService 2 on the same POF cache. A separate storage-disabled v13
  proxy is tested with a sole CE 26.10 eligible owner and a sole CE 15.1.1
  ineligible owner. This is not a rolling mixed-owner qualification.
  Independent sessions witness applied registration and removal before
  cancellation of withheld confirmations.
* On CE 26.10, separate tests cover two-proxy mTLS discovery
  and redirection, graceful and abrupt loss, listener recovery, queue
  expiry and independent Topics connections. These tests do not establish
  cross-provider message delivery or qualify other Extend server versions.
* gRPC CI checks Python 3.11 through 3.15, direct plaintext and mutual
  TLS, JSON and POF on the configured 14.1.2, 15.1.1, 26.1 and 26.10 lines
  and a 27.01 development snapshot. The separate NameService jobs use
  Python 3.11. See the workflow logs for resolved patch versions.

The `consumer instructions <https://github.com/oracle/coherence-py-client/blob/main/DEVELOPING.md#verify-an-installed-wheel>`_
explain how to repeat the checks. The
`Java fixture <https://github.com/oracle/coherence-py-client/tree/main/tests/fixtures/extend>`_
includes the classpath hashes and storage assertions. A source build passing
these checks does not qualify a published wheel.
