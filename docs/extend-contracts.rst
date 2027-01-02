..
   Copyright (c) 2026, 2027, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Migrating remote Extend cache operations
========================================

Use this guide to choose a Python operation or identify a gap before
moving an application from Java, C++ or .NET Extend. The comparison covers
the **remote** clients. A method on a cluster member can require access
to partition ownership, entry locks or task execution that a remote
client never receives.

The table describes the Python gRPC client. For the native Extend subset,
deployment requirements and an example using both providers, see :doc:`transports`.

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
     - ``associated_with`` or ``in_partitions``
     - Outermost query scope. Supply the service partition count for explicit IDs.
   * - Rank values or page results
     - Value comparators, ``top_values_by``, streamed batches and numbered pages
     - CacheService 3 adds forward ordered pages on qualified deployments.
   * - Cache a working set
     - Invalidate all or present keys, or refresh resident entries.
     - Listener-free readers require a finite TTL and capacity. Logical invalidation is unavailable.
   * - Read values through a key view
     - Local membership and predicate-scoped source operations
     - Chunks can observe different source states.
   * - Mutate through a view
     - Key or current-entry guards and proposed scalar values
     - Updates are atomic per entry. Projections remain read-only.
   * - Own a server trigger
     - Observe events and projections
     - Managed ownership needs a server contract.
   * - Combine concurrent operations
     - Separate read and write bundlers
     - Bundled puts and removals confirm completion without prior values.
   * - Hold a key or run a proxy task
     - Entry processors for work confined to entries
     - Remote locks and InvocationService need separate server contracts.

Queries and ordering
--------------------

**Empty key selections.** Pass ``keys=set()`` for an empty selection.
Omit both keys and filter only when the whole cache is intended. Older
clients affected by `empty selection issue 472`_ could send a whole-cache
request on v0 for an empty set. The repeated keys field cannot distinguish
the two cases. Python now completes empty processor calls locally and
uses an explicit never-matching filter for empty v0 aggregates. See
:doc:`entryprocessing` and :doc:`aggregation`.

**Partition selection.** An associated query visits the anchor's partition
even if the anchor is absent. Other keys can share that partition. The
partition masks decoded by ``QueryRecorder`` describe query execution.
They do not select the input. Java's `PartitionedFilter`_ accepts an
explicit service-sized set. The C++ and .NET clients include
`C++ PartitionSet`_ and `.NET PartitionSet`_ representations. A partition
set alone does not establish filter support.

Python ``in_partitions`` and the `Go partition queries`_ restrict
keys, entries and values. Require the actual service partition count, reject
duplicates and out-of-range IDs, and let an empty set select nothing. Avoid
hard-coding the test cluster's 257 partitions. On v0, retain one row per
wire key and derive values from entries to keep equal values at different
keys. Never deduplicate by value. Separate requests during redistribution
do not form a snapshot.

**Value controls.** Python and the `Go query controls`_ share the Java
encodings for comparison, ranking and compound groups. See :doc:`aggregation`.

* ``Extractors.compare`` compares two extracted values as in `C++`_ and `.NET`_.
  Natural numeric comparison can return a promoted difference. An explicit
  comparator returns an integer whose sign carries the ordering.
  ``Aggregators.top_values_by`` retains ties up to the requested count.
* ``Aggregators.group_by_multi`` preserves ordered components, nulls and POF
  numeric widths in a sequence of label/result pairs. Python and Go observed
  JSON-to-POF compound grouping errors on 14.1.2-0-10, 15.1.1-0-6, 26.1.0-0-0
  and the tested 26.10 build. The same queries passed on 27.01 build 86.
* The default sum and average use decimal arithmetic. On POF sessions,
  ``decimal_min`` and ``decimal_max`` use Java BigDecimal ordering, matching
  the `Go decimal fixtures`_. Java's conversion of primitive inputs through
  double can lose low bits above 53 bits. The
  `Go numeric fixtures`_ and `JS numeric controls`_ use the same
  explicit Long and Double operations as Python. See :doc:`aggregation`
  for the POF API and empty results. Verify older deployments for `DoubleMax issue 256`_
  before relying on negative-only or zero-only maxima.

**Navigation.** The `Java cache`_, `C++ cache`_ and `.NET cache`_ can copy
updated top and bottom anchors and a filter cookie from an Extend response.
The gRPC unfiltered traversal cookie cannot continue a filtered query.
Python can split one stream into batches or issue a fresh
zero-based offset request for each numbered page. Use the latter only
after verifying `sorted results`_ and `LimitFilter`_ on every route.
Advance only on success. Inserting 5 before ranks 10, 20, 30 and 40 after
reading the first two can return 20 again. Deletes can skip rows. Ties
can move even without a write.

The `Go paging study`_ found that all 24 entry-comparator requests failed
on build 86 across both protocols, serializers and stores. The comparator
slot takes values. Keep entry and key ordering out of that slot. Sorting
one page locally cannot order a whole result. On a qualified CacheService 3 route,
:ref:`ordered-query-pages` provides a separate key, value or entry target
and an opaque forward continuation on one stream. It does not provide
reverse traversal, reconnect resume or snapshot semantics.

Near-cache freshness
--------------------

`Java CachingMap`_, `C++ CachingMap`_ and `.NET CompositeCache`_ distinguish
all-key, present-key, logical and no-listener strategies. Their automatic
selection starts with present keys. Python's ``auto`` stays in that mode.
See :doc:`caches` for the v1 JSON and v0/v1 POF handle refresh options. Independent
readers invalidate by default. Acknowledged subscriptions permit fresh
fills after reconnect. Missed changes cannot be replayed.

* **Logical** excludes synthetic deletes in Extend. v0 lacks an expiry
  flag. On v1 a synthetic delete without expiry still cannot prove the
  value will reload unchanged. Python evicts on all observed deletes.
* **Listener-free** is an explicit opt-in for independent typed and
  encoded readers. See :ref:`listener-free-readers` for local write
  fences, age and space bounds, and the consequences of peer changes.
  A failed subscription never switches a reader into this mode.

Reading and writing views
-------------------------

The `Java view`_, `C++ view`_ and `.NET view`_ can fetch values on demand
after a membership check. A peer can change membership before that fetch.
In Python, ``key_view()`` holds keys only. Use ``view()`` for local value
reads or ``extracted_view()`` to keep a server-extracted field.
See :doc:`view-contracts` for publication and recovery.

Python's ``get_all_from_source()`` follows `Go view operations`_. It uses
the frozen predicate, bypasses near readers and preserves first-request
order. A missing row is distinct from a mapped null. Different chunks
can observe different source states. A failure, close or generation
change discards the staged answer. The ``aggregate_from_source()`` method
applies the restriction in **one** server operation. It rejects an
unrepresentable restriction because expanding the set or combining
partial averages can change the result.

Extend write paths check proposed entries against the view filter.
Python's ``proposed_view()`` admits strings and signed 32-bit integers
using immutable value comparisons and an optional storage-side key
guard. A proposal can replace an excluded mapping or insert a new one.
Choose ``updating_view()`` when the **current** entry must match the
predicate. It can move a member out of scope. ``writable_view()`` tests
only key eligibility on put. All three check current membership for
removal. A scoped clear removes matching entries individually. There is
no view expiry option, inverse projection or backing-cache truncate.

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
and discard previous values. Python offers two independent opt-in APIs.
``read_bundler()`` returns a presence flag and value per caller.
``write_bundler()`` follows the `Go write bundler`_ design. It serializes
batches in admission order and waits for a complete set of removal
confirmations. gRPC isolates metadata. Native Extend rejects it. See :doc:`caches` for deadline, expiry and
failure semantics. Use ordinary ``put`` or ``remove`` for prior values.

Python requires :ref:`verified-v1-expiry` for nonzero bulk and conditional
expiry on v1. A version label cannot establish `bulk expiry`_ or
`conditional expiry`_ support. Check `invokeAll failure reporting`_ on
v0 and `binary key conversion`_ for multi-key v1 POF puts to Java storage.
Build 86 contains the latter two fixes. Neither provides rollback.

Remote locks and proxy tasks
----------------------------

For guidance on named atomics, permits and coordination between Python
workers, see :doc:`concurrent`.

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

The stock gRPC services in `CE 27.01 build 90`_ lack the four contracts
tracked in `issue 497`_. The published descriptors list 29 `v0 cache RPCs`_.
The v1 proxy exposes one bidirectional RPC, ``subChannel``, with cache,
queue and topic as its `registered protocols`_. The `v1 cache requests`_
include continuous aggregation at CacheService protocol 2, which also
requires compatible storage members. For the later forward paging
contract and its three qualified snapshots see :ref:`ordered-query-pages`.

All eight protocol files in ``coherence-grpc-27.01-20261231.011330-90.jar``
match the `upstream schemas`_ at ``68ea03fc``. The table below describes
the published interfaces and proxy source. The build 86 measurements
above apply to that earlier deployment. The `JS client`_ and Go studies
provide independent examples of client behavior.

.. _extend-grpc-prerequisites:

How to qualify a deployment
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Before proposing a Python implementation, record the upstream contract,
deployed proxy and storage builds and test results in `issue 497`_. Check
every eligible route, including after failover. Keep the operation
disabled on routes that lack the required behavior.

.. list-table::
   :header-rows: 1
   :widths: 20 36 44

   * - Remote operation
     - What build 90 provides
     - Evidence needed from a supporting deployment
   * - Filtered paging and entry ordering
     - v0 ``entrySet`` streams ``Entry`` rows. The `v1 query handler`_
       returns ``BinaryKeyAndValue`` rows. Neither returns updated
       anchors. Unfiltered pages have a separate cookie. The
       `QueryMap comparator`_ orders values.
     - Verify forward traversal across ties using returned state.
       Qualify reverse navigation separately. Check invalid or expired state. Demonstrate key or entry
       ordering with keys and values that sort in opposite directions.
   * - Managed triggers
     - Both listener requests carry trigger bytes. Neither defines an
       ownership token or a lease. A peer can remove a matching rule.
     - Install equal rules from two owners. Lose an acknowledgement,
       reconnect and reconcile the registration or lease. Removing or
       expiring one owner's rule must leave the other in effect.
   * - Per-key locking
     - Neither cache protocol defines lock or unlock requests.
     - Contend from two clients on present and absent keys. Check
       immediate, timed and indefinite waits. Cancel during a grant,
       reject release by a different owner and verify cleanup on loss
       of the owner.
   * - Proxy invocation
     - v0 ``invoke`` takes a key and processor. The `v1 invoke handler`_
       interprets the agent as an entry processor. The stock proxy
       registers no InvocationService.
     - Submit a permitted task to the connected proxy. Verify its
       result, a denied task, execution failure and loss of the reply
       without replaying the task.

.. _`PartitionedFilter`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/util/filter/PartitionedFilter.java
.. _`Java cache`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-core-components/src/main/java/com/tangosol/coherence/component/net/extend/RemoteNamedCache.java
.. _`Java CachingMap`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/net/cache/CachingMap.java
.. _`Java view`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/net/cache/ContinuousQueryCache.java
.. _`Java bundling`: https://github.com/oracle/coherence/blob/e696aa9c434b37dd59a559113251845577bfb635/prj/coherence-core/src/main/java/com/tangosol/net/cache/BundlingNamedCache.java
.. _`Java invocation service`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-core-components/src/main/java/com/tangosol/coherence/component/net/extend/remoteService/RemoteInvocationService.java
.. _`v0 cache RPCs`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc/src/main/proto/services.proto
.. _`v1 cache requests`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc/src/main/proto/cache_service_messages_v1.proto
.. _`registered protocols`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc-proxy-common/src/main/resources/META-INF/services/com.oracle.coherence.grpc.GrpcServiceProtocol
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
.. _`Go decimal fixtures`: https://github.com/oracle/coherence-go-client/blob/c436844548f8d2d92cd11dc27a2d39ddd2b0c6c3/test/pof/DecimalFixtures.java
.. _`Go numeric fixtures`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/test/pof/NumericFixtures.java
.. _`Go paging study`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/docs/query-paging.md
.. _`Go view operations`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/docs/view-source.md
.. _`Go trigger study`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/docs/near-and-trigger-lifecycle.md
.. _`Go write bundler`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/coherence/write_bundle.go
.. _`JS numeric controls`: https://github.com/oracle/coherence-js-client/blob/c49ad8dd118a163cec81e86c43ecea0feec4f674/POF.md#L570-L596
.. _`JS client`: https://github.com/oracle/coherence-js-client/blob/c49ad8dd118a163cec81e86c43ecea0feec4f674/README.md
.. _`Go partition queries`: https://github.com/oracle/coherence-go-client/blob/bf3634009f2e8b249cfec7ee75a657e203f8e447/test/pof/README.md#queries-scoped-to-a-partition
.. _`v0 listeners`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc/src/main/proto/messages.proto
.. _`v1 listeners`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc/src/main/proto/cache_service_messages_v1.proto
.. _`DoubleMax issue 256`: https://github.com/oracle/coherence/issues/256
.. _`sorted results`: https://github.com/oracle/coherence/issues/228
.. _`LimitFilter`: https://github.com/oracle/coherence/issues/248
.. _`bulk expiry`: https://github.com/oracle/coherence/issues/234
.. _`conditional expiry`: https://github.com/oracle/coherence/issues/235
.. _`invokeAll failure reporting`: https://github.com/oracle/coherence/issues/253
.. _`binary key conversion`: https://github.com/oracle/coherence/issues/255
.. _`empty selection issue 472`: https://github.com/oracle/coherence-py-client/issues/472
.. _`issue 497`: https://github.com/oracle/coherence-py-client/issues/497
.. _`CE 27.01 build 90`: https://github.com/oracle/coherence/actions/runs/52863997273/job/163688621546
.. _`upstream schemas`: https://github.com/oracle/coherence/tree/68ea03fca03270d84c4a82acf3848b96c953a2d3/prj/coherence-grpc/src/main/proto
.. _`v1 query handler`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc-proxy-common/src/main/java/com/oracle/coherence/grpc/proxy/common/cache/NamedCacheProxyProtocol.java#L904-L944
.. _`v1 invoke handler`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-grpc-proxy-common/src/main/java/com/oracle/coherence/grpc/proxy/common/cache/NamedCacheProxyProtocol.java#L593-L632
.. _`QueryMap comparator`: https://github.com/oracle/coherence/blob/3b107710ff6563c3ddcc439c9fda017f279ebd08/prj/coherence-core/src/main/java/com/tangosol/util/QueryMap.java#L72-L96
