..
   Copyright (c) 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Migrating remote Extend cache operations
========================================

Use this guide to choose a Python operation or identify a gap before
moving an application from Java, C++ or .NET Extend. The comparison covers
the **remote** clients. A method on a cluster member can require access
to partition ownership, entry locks or task execution that a remote
client never receives.

The table distinguishes APIs available today from possible follow-up work.
A *client addition* can use an existing service on a qualified deployment.
A *server contract* needs a capability the stock gRPC interface does not
provide. Neither label indicates a new Python method.

.. list-table::
   :header-rows: 1
   :widths: 27 33 40

   * - Requirement
     - Python today
     - Decision
   * - Query a subset of partitions
     - One anchor via ``associated_with``
     - Client addition for explicit partition IDs
   * - Rank values or page results
     - Value comparators, streamed batches and numbered pages
     - Additional value controls fit. Entry ordering and returned anchors need a server contract.
   * - Cache a working set
     - Invalidate all or present keys. Auto selects present keys.
     - Logical and listener-free modes require explicit acceptance of stale reads.
   * - Read values through a key view
     - Local membership and an independent source query
     - Client addition for a predicate-scoped fetch
   * - Mutate through a view
     - Single-key guarded writes for key predicates
     - Keep value-dependent writes disabled without an atomic guard.
   * - Own a server trigger
     - Observe events and projections
     - Managed ownership needs a server contract.
   * - Combine concurrent operations
     - Read bundling and explicit bulk operations
     - Client addition for confirmation-only writes and removes
   * - Hold a key or run a proxy task
     - Entry processors for work confined to entries
     - Remote locks and InvocationService need separate server contracts.

Queries and ordering
--------------------

.. warning::

   On Python revisions affected by `empty selection issue 472`_, passing
   ``keys=set()`` to v0 ``invoke_all`` or ``aggregate`` selects the entire
   cache. Skip the call for an empty selection. With two entries on CE
   build 86, Count returned two and a no-op invocation yielded both keys
   on v0. The same calls returned zero and no keys on v1 across both
   serializers and both stores. V0 repeated keys
   encode an empty list and an omitted list identically. V1 has a distinct
   keys arm. Test both cases before using a processor that mutates data.

**Partition selection.** An associated query visits the anchor's partition
even if the anchor is absent. Other keys can share that partition. The
partition masks decoded by ``QueryRecorder`` describe query execution.
They do not select the input. Java's `PartitionedFilter`_ accepts an
explicit service-sized set. The C++ and .NET clients include
`C++ PartitionSet`_ and `.NET PartitionSet`_ representations. A partition
set alone does not establish filter support.

The `Go partition queries`_ demonstrate an outermost partition restriction on
keys, entries and values. Require the actual service partition count, reject
duplicates and out-of-range IDs, and let an empty set select nothing. Avoid
hard-coding the test cluster's 257 partitions. On v0, retain one row per
wire key and derive values from entries to keep equal values at different
keys. Never deduplicate by value. Separate requests during redistribution
do not form a snapshot.

**Value controls.** Python already offers extraction, value sorting, top-N,
grouping, priority controls and :doc:`aggregation`. The following additions
can use existing operations. The `Go query controls`_ show the Java encodings and result types.
Check the result inside groups and composite results as well.

* Comparison of two extracted values is available in `C++`_ and `.NET`_.
  Natural numeric comparison can return a promoted difference. An explicit
  comparator returns an integer whose sign carries the ordering. Keep ties
  when ranking extracted values. A comparator on an extremum should return
  the selected value or null.
* Python's POF group result uses hashable keys and rejects a list-valued
  multi-extractor. A compound result needs ordered components, including
  nulls, and distinct numeric widths. A sequence of key/result pairs avoids
  collapsing keys under Python equality. Go observed JSON-to-POF compound
  grouping errors on 14.1.2-0-10, 15.1.1-0-6, 26.1.0-0-0 and 26.10.
  The same combination passed on 27.01 build 86.
* Keep decimal sum and average semantics. Java's conversion of primitive
  inputs through double can lose low bits above 53 bits. The
  `Go numeric fixtures`_ and `JS numeric controls`_ show how to request
  explicit Long or Double arithmetic via POF. Stock JSON lacks these
  aliases. Preserve signed 64-bit overflow, floating-point behavior and
  empty results. Verify older deployments for `DoubleMax issue 256`_
  before relying on negative-only or zero-only maxima.

**Navigation.** The `Java cache`_, `C++ cache`_ and `.NET cache`_ can copy
updated top and bottom anchors and a filter cookie from an Extend response.
The gRPC unfiltered traversal cookie cannot continue a filtered query.
Python's :doc:`querying` APIs split one stream into batches or issue a fresh
zero-based offset request for each numbered page. Use the latter only
after verifying `sorted results`_ and `LimitFilter`_ on every route.
Advance only on success. Inserting 5 before ranks 10, 20, 30 and 40 after
reading the first two can return 20 again. Deletes can skip rows. Ties
can move even without a write.

The `Go paging study`_ found that all 24 entry-comparator requests failed
on build 86 across both protocols, serializers and stores. The comparator
slot takes values. Keep entry and key ordering out of that slot. Sorting
one page locally cannot order a whole result. Anchored navigation needs
returned state and invalidation rules. Repeatable reads additionally need
snapshot semantics.

Near-cache freshness
--------------------

`Java CachingMap`_, `C++ CachingMap`_ and `.NET CompositeCache`_ distinguish
all-key, present-key, logical and no-listener strategies. Their automatic
selection starts with present keys. Python's ``auto`` stays in that mode.
See :doc:`caches` for the separate v1 JSON handle refresh option. Independent
readers always invalidate. An acknowledgement permits a fresh fill. It
cannot recover changes missed while disconnected.

* **Logical** excludes synthetic deletes. A local hit could outlive a
  server eviction or expiry. A synthetic flag alone cannot distinguish
  them, and v0 has no expiry flag. A client could offer that precise policy
  with a hard age bound, eviction on ambiguous events, invalidation on
  reinsertion and a purge on loss of coverage. Do not promise eviction-only
  suppression without reliable cause information.
* **Listener-free** can suit immutable, versioned keys. An overwrite,
  remove, truncate or same-name replacement by a peer can remain invisible.
  Require a finite lifetime counted from the start of a fill, bounded
  space and fences against overlapping local mutations. Drop late results,
  clear on observed lifecycle changes and start cold on reconnect.
  Capacity alone cannot limit staleness. Use direct reads if peer
  freshness matters.

Both would be distinct opt-ins. Neither should silently replace a failed
subscription.

Reading and writing views
-------------------------

The `Java view`_, `C++ view`_ and `.NET view`_ can fetch values on demand
after a membership check. A peer can change membership before that fetch.
In Python, ``key_view()`` holds keys only. Use ``view()`` for local value
reads or ``extracted_view()`` to keep a server-extracted field.
See :doc:`view-contracts` for publication and recovery.

A scoped source read can follow `Go view operations`_. Freeze the original
predicate and intersect it with the requested keys at the server. Bypass
near readers and leave the key view unchanged. Coalesce repeated serialized
keys, preserve first-request order and distinguish a missing row from a
present null. Use bounded chunks under one deadline or a single filtered
scan if a key cannot be restricted safely. Reject unsolicited and duplicate
rows. Discard the staged answer on failure, close or generation change.
Different chunks can observe different source states. For a scoped aggregate
apply the restriction in **one** server operation. Reject an unrepresentable
restriction. Expanding the set or combining partial averages can
change the result.

Extend write paths check proposed entries against the view filter. A
check on the client cannot protect a concurrent change to the stored value.
Python's ``writable_view()`` uses a server-side key predicate. A value rule
needs a decision on both the current and proposed entry under the same
entry lock. Define whether a write can bring an absent or excluded key into
scope, whether it can move a member out and how mapped nulls behave.
A removal must check current membership. Require a supported processor
that can make those decisions and apply any expiry atomically. Otherwise
leave the operation unavailable. Keep arbitrary inverse projections and
backing-cache clear through a filtered view unsupported.

A scoped bulk processor can guard each key independently. Reject repeated
targets. A missing row or null result alone cannot prove application.
A terminal failure may follow mutations. Withdraw the affected generation,
reload authoritative state and do not replay the request. Closing a view
cannot undo admitted work.

Trigger ownership
-----------------

The remote clients send the serialized trigger during registration
and removal. Both `v0 listeners`_ and `v1 listeners`_ carry trigger bytes.
A trigger can veto or rewrite a peer's update. An ordinary listener or
``listen_projected()`` only observes events. Python has no managed trigger
handle.

In the `Go trigger study`_, a peer put of -10 succeeded but an ignore rule
kept the stored value at 10. The rule still applied immediately and 300 ms
after the installing session closed in all eight combinations. Explicit
matching removal from the peer restored ordinary writes. The observation
establishes neither permanence nor ownership of an equal rule.

Manage rules administratively. Retain the target, scope, serializer and
exact rule. After an interrupted acknowledgement the outcome is unknown.
Reconcile with the service before changing anything, including after
same-name cache recreation. Automatic reinstall can duplicate a rule.
Automatic cleanup can remove a peer's rule. A managed API needs an
authoritative registration identity, owner checks, status lookup and
conditional removal or a lease. Keep trigger mutation out of ordinary
listener restoration.

Concurrent writes and removals
------------------------------

`Java bundling`_, `C++ bundling`_ and `.NET bundling`_ can combine writes
and discard previous values. Python's ``read_bundler()`` handles reads.
Use ordinary ``put`` and ``remove`` when the previous value matters. A
preliminary read can race another writer.

A separate opt-in worker could follow the `Go write bundler`_ design.

* Bound collection time and request size. Serialize batches in admission
  order within one worker. A repeated wire key, different operation or
  change in expiry starts a new batch. Isolate caller metadata. Other
  writers can interleave.
* Confirm a put batch with ``put_all``. For removal, use a supported
  per-key processor with a defined absent-key result and require all
  expected replies and terminal success. Never infer prior values.
* Count queue time against each deadline. Drop cancelled work before
  dispatch. After dispatch, cancellation or close can leave partial
  effects. Fence near-cache fills through completion. Retire a failed
  worker, fail waiting calls and reconcile before submitting more work.
  Leave the source handle open.

Python rejects nonzero v1 bulk and conditional expiry even on newer
proxies. A version label cannot establish `bulk expiry`_ or
`conditional expiry`_ support. Check `invokeAll failure reporting`_ on
v0 and `binary key conversion`_ for multi-key v1 POF puts to Java storage.
Build 86 contains the latter two fixes. Neither provides rollback.

Remote locks and proxy tasks
----------------------------

The three remote cache clients send per-key lock and unlock requests
with a Boolean result. The key can be absent. A zero wait tries once, a
positive wait is in milliseconds and -1 permits indefinite waiting.
All three reject the all-keys sentinel. The gRPC cache services lack
acquire and release requests. A Python process lock cannot exclude a
remote writer. Use a single entry processor when it can express the
entire update. A multi-call lock needs server-recognized ownership,
reentrancy rules, resolution of late grants and fencing after owner loss.
Do not silently reacquire on reconnect.

The `Java invocation service`_, `C++ invocation service`_ and
`.NET invocation service`_ send one non-null task to the connected proxy.
They reject an explicit member collection, including an empty one, and
map the single response to the client's local member. Keep directed
fan-out and whole-cache locking out of the remote parity target.
A gRPC cache invocation runs an entry processor. There is no proxy task
request. Supporting one would need an authorized task registry, negotiated
argument and result formats, identity and cancellation rules. Never replay
a task after losing its reply.

Scope and evidence
------------------

This assessment compares the linked remote sources with Coherence CE
27.01 build 86. Its `v0 cache RPCs`_ and `v1 cache requests`_ define
the available operations. The `registered protocols`_ are cache, queue
and topic. CacheService protocol 2 adds continuous aggregation, which
also requires compatible storage members. Check every eligible proxy
and owner after upgrades or failover. The `JS client`_ provides a second
v0/v1 reference for query, view and near-reader behavior. The linked
Go and JS measurements describe their tested combinations. They do not
confer Python API support.

.. _`PartitionedFilter`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/util/filter/PartitionedFilter.java
.. _`Java cache`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core-components/src/main/java/com/tangosol/coherence/component/net/extend/RemoteNamedCache.java
.. _`Java CachingMap`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/net/cache/CachingMap.java
.. _`Java view`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/net/cache/ContinuousQueryCache.java
.. _`Java bundling`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/net/cache/BundlingNamedCache.java
.. _`Java invocation service`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core-components/src/main/java/com/tangosol/coherence/component/net/extend/remoteService/RemoteInvocationService.java
.. _`v0 cache RPCs`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-grpc/src/main/proto/services.proto
.. _`v1 cache requests`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-grpc/src/main/proto/cache_service_messages_v1.proto
.. _`registered protocols`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-grpc-proxy-common/src/main/resources/META-INF/services/com.oracle.coherence.grpc.GrpcServiceProtocol
.. _`C++ PartitionSet`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/net/partition/PartitionSet.cpp
.. _`.NET PartitionSet`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Net/Partition/PartitionSet.cs
.. _`C++ cache`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/component/net/extend/RemoteNamedCache.cpp
.. _`.NET cache`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Net/Impl/RemoteNamedCache.cs
.. _`C++ view`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/net/cache/ContinuousQueryCache.cpp
.. _`.NET view`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Net/Cache/ContinuousQueryCache.cs
.. _`C++ bundling`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/net/cache/BundlingNamedCache.cpp
.. _`.NET bundling`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Net/Impl/BundlingNamedCache.cs
.. _`C++ invocation service`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/component/net/extend/RemoteInvocationService.cpp
.. _`.NET invocation service`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Net/Impl/RemoteInvocationService.cs
.. _`C++`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/util/extractor/ComparisonValueExtractor.cpp
.. _`.NET`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Util/Extractor/ComparisonValueExtractor.cs
.. _`C++ CachingMap`: https://github.com/oracle/coherence-cpp-extend-client/blob/7e496a1f9b077fd79966e16470776262f3fd12f8/src/coherence/net/cache/CachingMap.cpp
.. _`.NET CompositeCache`: https://github.com/oracle/coherence-dotnet-extend-client/blob/4fc55aab3a87d8834cd73310e4d26e258a1ded8e/src/Coherence/Net/Cache/CompositeCache.cs
.. _`Go query controls`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/test/pof/README.md#comparison-ranking-and-compound-groups
.. _`Go numeric fixtures`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/test/pof/NumericFixtures.java
.. _`Go paging study`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/docs/query-paging.md
.. _`Go view operations`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/docs/view-source.md
.. _`Go trigger study`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/docs/near-and-trigger-lifecycle.md
.. _`Go write bundler`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/coherence/write_bundle.go
.. _`JS numeric controls`: https://github.com/oracle/coherence-js-client/blob/c49ad8dd118a163cec81e86c43ecea0feec4f674/POF.md#L570-L596
.. _`JS client`: https://github.com/oracle/coherence-js-client/blob/c49ad8dd118a163cec81e86c43ecea0feec4f674/README.md
.. _`Go partition queries`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/test/pof/README.md#queries-scoped-to-a-partition
.. _`v0 listeners`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-grpc/src/main/proto/messages.proto
.. _`v1 listeners`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-grpc/src/main/proto/cache_service_messages_v1.proto
.. _`DoubleMax issue 256`: https://github.com/oracle/coherence/issues/256
.. _`sorted results`: https://github.com/oracle/coherence/issues/228
.. _`LimitFilter`: https://github.com/oracle/coherence/issues/248
.. _`bulk expiry`: https://github.com/oracle/coherence/issues/234
.. _`conditional expiry`: https://github.com/oracle/coherence/issues/235
.. _`invokeAll failure reporting`: https://github.com/oracle/coherence/issues/253
.. _`binary key conversion`: https://github.com/oracle/coherence/issues/255
.. _`empty selection issue 472`: https://github.com/oracle/coherence-py-client/issues/472
