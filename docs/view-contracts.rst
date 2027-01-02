..
   Copyright (c) 2026, 2027, Oracle and/or its affiliates.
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
on the server. Choose a writable full view to guard writes by key,
current entry or proposed value. Each view waits for both subscriptions,
a complete query and reconciliation before
publishing the initial result. Snapshots are local. Losing event coverage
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
local filtering and indexing. In all three clients a continuous query
cache can also forward an index request to the backing cache.
Some configurations allow writes through an untransformed view. Python
requires an explicit choice of write policy for this case.
A ``ProjectedView`` keeps the matching keys and results. Only a locally
computed projection needs the original source values.

Python's ``index()`` indexes the stored value or projection. Full-value
views also support multiple independent property indexes with ``index_by()``.
Each index is local to one generation. Equality uses encoded bytes.
Ordered ranges compare numeric values or strings and break ties by
serialized key bytes. See :ref:`local-projection-indexes`.

All view modes support local selection over a detached
snapshot. The optional local ordering function uses serialized key ties.
A key view loads no values. Python can also restrict a subscription by
serialized key or by a synchronous predicate over committed rows. Both
filters apply before the subscription budget is charged.

A Python ``cache.add_index()`` request targets the server. Use ``get_from_source()``
or ``get_all_from_source()`` to fetch matching values under the frozen
predicate. All views support scoped source queries and aggregation. A
fresh result can differ from the last committed local image.

The JavaScript and Go clients also support independently closable typed
and encoded readers. Python offers an entry or byte capacity per reader.
Requesting the same cache again in one session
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

Present-key mode waits for a key subscription before a cacheable read.
Eviction retires the reader's interest. During recovery a reader cannot
reuse an old fill. Automatic mode chooses present-key invalidation
for the reader's lifetime. Both protocols support these modes.
Handle-level v1 JSON refresh remains available separately.

See :doc:`extend-contracts` for the freshness trade-offs of logical
and listener-free caching and the requirements for fetching source
values through a key view.

Write-through limits
--------------------

Choose ``writable_view()`` for key eligibility or ``updating_view()``
to require a current match. Both policies support scoped processors.
Use ``proposed_view()`` to admit a new string, signed 32-bit integer or
supported record independently of the old value. The client checks
the proposal locally and leaves any key test to storage. All removals
require current membership. See :ref:`guarded-view-writes` for the
gRPC and native Extend predicate and expiry restrictions.

A composite entry processor records the guard decision and applies a
conditional put or removal under the same entry lock. Batches can change
some entries before failing. A lost reply can hide a committed write.
The client reloads the affected view without repeating the operation.
A failure from an older generation cannot withdraw a newer one.
