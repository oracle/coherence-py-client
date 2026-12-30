..
   Copyright (c) 2026 Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Local views and independent readers
===================================

What to use today
-----------------

Choose a :doc:`continuous view <querying>` when membership in a filtered
result matters. Choose ``cache.key_view(predicate)`` for membership alone,
``cache.view(predicate)`` for keys and values,
``cache.projected_view(predicate, project)`` for a locally computed result,
or ``cache.extracted_view(predicate, extractor)`` for a property extracted
on the server. For atomic single-key writes with a key-only predicate,
use ``cache.writable_view(predicate)``. Each waits for both subscriptions, a complete query and reconciliation before
publishing the initial result. Reads are local. Losing event coverage
withdraws the result until recovery succeeds. Use ``view.changes()`` to
observe committed local transitions, including a reset and fresh replay
after a gap. Use ``cache.listen_projected()`` for individual server-side
event projections. Neither protocol replays every missed source event.

Choose an :doc:`independent near reader <caches>` for repeated key reads.
A miss goes to the backing cache. A capacity limit evicts individual
entries, so resident keys never describe the complete backing set. Each
reader has its own capacity, expiry, counters and lifetime. An optional
handle-level cache remains separate. Neither kind of reader grants write
access. Use the backing cache for writes.

Java and Extend comparisons
----------------------------

Java's ``MapViewBuilder`` and the C++ and .NET Extend ``ViewBuilder`` APIs
offer key and value modes and a mapping extractor. Their continuous query
caches can fetch values for keys on demand. Maintaining values enables
local filtering and indexing. In Java, an index requested through a
value-caching continuous query cache can also affect the backing cache.
Some configurations allow writes through an untransformed view. Python
requires explicit opt-in through ``writable_view()`` for this case.
A ``ProjectedView`` keeps the matching keys and results. Only a locally
computed projection needs the original source values. Its ``index()`` method
creates an index for one generation of the local image. Equality uses
encoded bytes. Ordered ranges compare numeric values or strings and keep
all tied keys. All view modes support local selection over a detached
snapshot. Python predicates run outside publication and a key view loads
no values.
A Python ``cache.add_index()`` request targets the server. Fetch values
explicitly from the backing cache if a key view is insufficient. Membership
may change between a local check and a remote read.

The JavaScript client supports independently closable typed and encoded
readers. Python uses that same lifetime model with Python's existing
choice of entry or byte capacity. Go's near-cache options are tied to a
named handle. In Python, requesting the same cache again in one session
still requires compatible cache options. Create readers on that handle
when consumers need different budgets. Closing a reader releases its
registration only. Closing a view releases its selectors only. Neither
action releases the backing cache.

Why independent readers invalidate on every change
--------------------------------------------------

Java's ``CachingMap`` supports several listener strategies. An all-entry
lite subscription covers a key even before its first read returns.
This lets Python revoke a pending fill on an intervening change. Sharing
a full listener does not authorize a reader to install an event value.
A gap clears every affected reader and invalidates old fills. A local
mutation also blocks admission for affected keys until it settles.

Listening only for resident keys would require an acknowledged
subscription before each first read, safe retirement on eviction and
re-registration during recovery. Automatically switching strategies
would need overlapping coverage during each transition. Suppressing
synthetic events can hide expiry. Disabling listeners leaves a window
of stale reads until local expiry. None of these strategies is offered
on independent readers. Existing handle-level v1 JSON refresh remains
available. Both v0 and v1 already support the event coverage required
for independent invalidation.

Write-through limits
--------------------

A ``WritableView`` uses one composite entry processor to record the key
predicate decision and apply a conditional put or remove. Removal also
checks that the entry exists. Both checks use the same guard and run
under the same entry lock. The processor result distinguishes a confirmed
rejection from a missing reply.

Value-dependent membership, inverse projections and bulk updates are
outside this API. Use the backing cache for those writes. If an invocation
fails, the client reloads the affected view without repeating the
operation. A failure from an older generation cannot withdraw a newer one.
