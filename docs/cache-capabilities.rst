..
   Copyright (c) 2027 Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

.. _effective-cache-capabilities:

Cache operation capabilities
============================

``session.capabilities`` describes the adapter and its selected ordinary
connection. ``cache.is_ready()`` describes cache readiness. Neither proves
that the storage owners can execute a particular operation. Topic and queue
connections have independent profiles.

Use ``await cache.probe_capabilities(*operations)`` for ordered, immutable
per-operation diagnostics. Pass one to 32 distinct nonzero uint32 IDs, or
members of ``CacheOperation``. Unknown IDs are allowed so callers can inspect
a newer contract without assuming support.

.. code-block:: python

    from coherence import CacheOperation

    bulk, pages = await cache.probe_capabilities(
        CacheOperation.BULK_EXPIRY, CacheOperation.ORDERED_PAGES
    )
    print(bulk.client_supported, bulk.protocol_supported,
          bulk.deployment_allowed, bulk.effective)

Each report distinguishes:

* ``client_supported``: whether this Python adapter has the operation.
* ``protocol_supported``: whether the observed protocol supports the original
  operation, independently of the capability protocol.
* ``deployment_allowed``: local permission, including the explicit expiry
  deployment policy. It is not a server or storage-owner assertion.
* ``effective``: fresh server evidence, one of ``UNKNOWN``, ``SUPPORTED``,
  ``UNSUPPORTED`` or ``UNAVAILABLE``. Unavailable evidence can reflect missing
  owners or a changing service. Unknown is never permission.

The report also names the selected serializer, transport and observed cache
protocol version. Serializer selection does not establish compatibility with
arbitrary application classes or a particular backing store.

gRPC v1 probes negotiate a separate CacheService 4--1 stream, ensure the exact
cache and require the matching complete response. The ordinary session can
still report CacheService 1. Older connections and native Extend report
effective support as ``UNKNOWN``; they do not infer it from release names,
readiness or local API coverage. A report contains no guard and is immediately
historical. Saving one cannot authorize a later call.

Opt-in guarded calls
--------------------

Set ``Options(guarded_cache_operations=True)`` on a gRPC session to require
fresh effective support for the following operations. The default is false.
Native Extend rejects this option because it has no equivalent guard protocol.

.. list-table::
   :header-rows: 1

   * - ID / ``CacheOperation``
     - Guarded Python calls
   * - 1 / ``ORDERED_PAGES``
     - Opening and continuing ``ordered_pages`` on its own cursor stream.
   * - 2 / ``BULK_EXPIRY``
     - ``put_all`` and write-bundler puts with nonzero expiry.
   * - 3 / ``CONDITIONAL_EXPIRY``
     - ``put_if_absent`` with nonzero expiry, including inherited defaults.
   * - 4 / ``CONTINUOUS_AGGREGATION``
     - Maintained definition registration, query and removal.
   * - 5 / ``MANAGED_TRIGGER``
     - Reserved server contract; no Python operation is delivered.

Typed and encoded expiry calls use the same rules. Only positive millisecond
expiry or ``-1`` is eligible. Zero/default-expiry calls keep their ordinary
path. The existing ``VerifiedV1Expiry`` allowlist remains mandatory for
nonzero gRPC v1 expiry, and both the ordinary binding and dedicated operation
stream must pass it. Capability support does not override this policy.

Each call probes immediately before dispatch on the same ensured stream,
cache and operation. Guards remain private and are never reused as cached
permits. A page continuation probes again; cursor release remains available
without a guard. A maintained handle's local release does not remove the
shared remote definition. Unsupported or unavailable evidence raises
``CapabilityError`` before sending the guarded handler. Older peers refuse
guarded operations without an unguarded fallback; ordinary cache calls remain
usable.

Loss, lifetime and outcomes
--------------------------

Release, destroy, acknowledged truncate, event-stream gaps, cache-ID changes
and connection replacement invalidate outstanding evidence. Server-side
guards also validate service and owner-topology changes that a client may not
yet have observed. A replacement with the same numeric cache ID does not
inherit a permit.

Cancellation before a guarded mutation is dispatched is ordinary cancellation.
After possible dispatch, an interrupted confirmation raises
``CacheOperationOutcomeUnknown`` with the original cause; caller cancellation
retains ``CancelledError`` with the unknown-outcome exception as its cause.
Write-bundler callers retain the existing ``WriteOutcomeUnknown`` contract.
Cancelling one included caller does not cancel its siblings. No mutation is
automatically replayed. A matching remote error is a confirmed rejection, not
a promise that arbitrary server code rolled back every effect.

Qualification boundary
-----------------------

The CacheService 4 contract was independently qualified on development
snapshots CE 26.1 build 77, CE 26.10 build 82 and main build 104. This is not a
claim that their GA predecessors contain it, or that all deployment layouts
are eligible. All client releases remain held pending explicit clearance.

``tests/cache_capabilities.py`` exercises the public API against two actual
storage owners and a separate proxy, JSON/POF clients and Java/POF stores.
It checks the four owner markers, actual class/resource origins, independent
v0 reads and Java storage, expiry, cursor continuations, shared definitions,
bundles, cache replacement and a held applied write without replay. Supply
an independently verified manifest with ``cp`` (ordered absolute JAR paths),
``files`` (their SHA-256 digests), ``classes`` and ``resources`` (provider and
entry digests). No downloads or release-label discovery occur in the runner.

.. code-block:: shell

    JAVA_HOME=/path/to/jdk21 python -m tests.cache_capabilities \
        /path/to/verified-classpath.json /path/to/new-output-directory

The unit suite separately exercises malformed reports, downgrade, lifecycle
races, rejection, pre-dispatch cancellation and partial/lost confirmations.
