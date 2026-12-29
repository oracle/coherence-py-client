..
   Copyright (c) 2026 Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Local views and independent readers
===================================

What to use today
-----------------

Choose a :doc:`read-only view <querying>` when membership in a filtered
result matters. Python keeps matching keys and values together. It waits
for both subscriptions, a complete query and reconciliation before
publishing the initial result. Reads are local. Losing event coverage
withdraws the result until recovery succeeds.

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
Some configurations allow writes through an untransformed view. Python's
``CacheView`` always caches values, has no local index API and stays
read-only. A Python ``cache.add_index()`` request targets the server.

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

Contracts for future review
---------------------------

The following options are design proposals. They introduce no public
methods in this release. Each must retain typed key identity, explicit
resource limits and the existing recovery rules. Each can be reviewed
and tested separately.

Keys only
~~~~~~~~~

Keep only serialized keys in the published result. Count their bytes
and entries, including during replacement. Membership, size and key
snapshots stay local. A value read would explicitly query the backing
cache with both the key and predicate, since a key can leave the result
between reads. Distinguish a missing row from a present null. Never
fill a hidden value cache. Test predicate exit during loading, a
concurrent delete during a read, truncation and recovery.

Both protocols have filtered key queries and lite event subscriptions.
They can support this mode without a new message. Use key-only queries
for repairs too. A full subscriber sharing an event route may still cause
the server to send value bytes.

Projection
~~~~~~~~~~

Freeze a deterministic extractor alongside the original predicate.
Determine membership using the original value and keep only the
projected result. Preserve a projected null as a member. Apply the same
extraction rules on the initial scan, repair and recovery. A failed
projection must never publish a partially transformed batch. Require
tests for absent properties, nulls, typed numeric widths and a change
to a field outside the projection.

A bounded client-side projection can consume existing entry queries
and recheck dirty keys. It still transfers full values. Reducing network
traffic requires server-side projection with matching key, extraction
and null semantics for every query and event path. Verify those controls
on each protocol and serializer before offering that guarantee.

Local queries
~~~~~~~~~~~~~

Evaluate a declared subset of predicates on one published generation.
Reject unsupported operators before scanning. Return detached rows,
including duplicate values. Keep a query entirely local and fail an
active cursor if its generation is withdrawn. Compare results with
server queries for typed equality, nulls and ordered ties. Client
evaluation needs no new RPC. Arbitrary Java methods and comparators
cannot be assumed to run locally.

Local indexes
~~~~~~~~~~~~~

Give local indexes an explicit lifetime and a separate memory budget.
Build against one generation and publish together with the rows after
replaying concurrent changes. Update or remove index entries on every
repair. Retire indexes on reset. Test indexed results against a local
scan before and after updates, removals, failed builds and recovery.
Dropping a local index must never remove a server index. This needs
client-side data structures only. Ordered indexes also need an ordering
that agrees with the supported extractor and scalar types.

Event transformations
~~~~~~~~~~~~~~~~~~~~~

Deliver transitions from committed view membership. A transition into
the view is an insert and an exit is a delete. Transform old and new
values independently and distinguish unavailable payloads from mapped
nulls. Expose a reset after a gap instead of inventing missing changes.
Test lite and full sharing, priming, expiry and slow consumers. A local
observer can compare committed generations using existing RPCs, which
can coalesce intermediate changes. Per-event server transformations
require verified transformer registration and payload support. v0
cannot report an explicit expiry bit. Neither protocol here provides
replay of every change missed during a gap.

Optional write-through
~~~~~~~~~~~~~~~~~~~~~~

Require explicit opt-in and an untransformed view. Reject proposed
entries outside the predicate. For removal and conditional changes,
verify current membership and apply the mutation atomically on the
server. A client-side precheck alone races with concurrent writers.
Wait for a confirmed outcome and reconcile through the normal event
path. After a timeout, recheck the affected keys without replaying the
write. Test a competing update, predicate exit, partial bulk failure
and loss of the reply.

Ordinary backing writes are available today. A constrained view write
requires a server-side conditional operation or entry processor that
can enforce membership and report the result on both protocols.
Where existing processors cannot express that operation, additional
server support is required. Projected views have no general inverse
and would remain read-only.
