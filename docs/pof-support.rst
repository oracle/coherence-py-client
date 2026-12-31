..
   Copyright (c) 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

POF compatibility and migration
===============================

Use JSON for existing sessions and select POF explicitly on a new session.
The client uses typed keys in both the native POF API and the encoded value
API. The proxy's storage format determines whether a server-side conversion
is needed. See :doc:`pof-profile` for the measured conversion counts.

Protocol support
----------------

The table covers the experimental POF API. The serializer rows also identify
the default JSON path. **Yes** means the path is exercised with this protocol.
**Wire** means the client has a Java-verified encoding. The server must still
support that operation, property and result type. **Excluded** means request
construction raises ``UnsupportedType`` for POF. **Blocked** indicates a
known server limitation. No request switches to JSON
to handle an unsupported type.

.. csv-table::
   :file: pof-support.csv
   :header-rows: 1
   :widths: 16 33 10 10 31

The live matrix uses separate storage and proxy JVMs on CE 14.1.2-0-10,
15.1.1-0-6, 26.1.0-0-0, 26.10 and 27.01-SNAPSHOT (builds 64 and 66).
CE 14.1.1 is a container startup check only. The tests select each protocol
independently. Applications should use ``Session.create`` for negotiation.
An unimplemented v1 handshake permits v0. A rejected POF handshake fails.
Unknown serializer names and a POF context on a JSON session raise
``ValueError``. Java serialization is a storage option in this matrix.

Primitive arrays and BigInteger
-------------------------------

Use the explicit numeric and array types in ``coherence.pof`` described in
:doc:`serialization`. The client checks Java's signed int128 range for
``BigInteger``. The Python tests reuse the
`JS Java type fixtures <https://github.com/oracle/coherence-js-client/tree/37681e8d7d751ab490b13a159058a689d36180bd/test/pof>`_
and ``FutureFixtures`` for the shared primitive arrays and integer cases.
The live checks cover v0 and v1 against both storage formats, including
distinct Long and BigInteger keys, equality queries, previous values
and exact encoded reads. This coverage uses the five CE lines above
through 27.01 snapshot build 74.

Partition-aware keys
--------------------

Register a matching Python binding for each portable key class. The Java
service determines placement. A Java key implementing ``KeyAssociation``
returns a parent key, while a ``PartitionAwareKey`` supplies a partition ID.
The Python writer must encode all the fields that Java uses for this
decision. Send an ordinary key object. The client does not accept a
caller-supplied partition decoration.

The split-member tests register a child key and a key with an explicit
partition ID on POF storage. Java checks each key with its partitioning
strategy and a partition-scoped query, including a check that the key is
absent from its different natural partition. Python and Java exchange
single and bulk writes, reads, deletes and key events on v0 and v1.
For a custom class or storage serializer, verify that the proxy and
storage service have the required class and serialization configuration.

Use ``Filters.associated_with(predicate, key)`` to scope a query to a
partition or ``predicate.in_partitions(count, ids)`` for explicit IDs.
See :doc:`querying` for the additional v0 key storage and
value-query traffic.

Query filters and projections
-----------------------------

The collection and array containment builders use the same Java filters.
Supply explicit numeric widths. For example, ``Int32(1)`` and ``Int64(1)``
are distinct. An empty operand set matches every collection with
``contains_all`` and none with ``contains_any``. Use ``array_contains_any``
for at least one matching element of a Java object array.

``Filters.regex`` uses Java full-string matching. ``Filters.like`` defaults
to no escape, just like Java. Pass ``escape="0"`` to retain the previous
digit-zero escape. Escapes must be a single, non-surrogate Java character.

``Processors.extract("owner,balance")`` returns a list in extractor order,
for example ``["Ada", Int64(42)]``. A null field contributes ``None``.
In the Account fixture a missing entry yields ``[None, None]``, while
requesting an unknown property of an existing Account raises a server error.
Use a sequence of extractors in ``MultiExtractor`` for nested properties.
Parameterized universal extractors and ``PredicateFilter`` (including Python
callbacks) are rejected locally. Server method policies still apply.

Keys and binary property paths
------------------------------

Use ``Extractors.key()`` for the whole key or ``Extractors.key("tenant")``
for a property on the materialized key. Both JSON and POF sessions support
these key extractors on POF and Java storage.

For direct access to an indexed field, use a POF session and a cache with
POF storage. In the Account fixture, property 1 holds a Java Long balance.
The composite key also has a Long at index 1. This example reads both
fields and updates the balance while preserving the other properties.

.. code-block:: python

    from coherence import Extractors, Processors
    from coherence.extractor import MultiExtractor, PofUpdater
    from coherence.pof import Int64

    balance = Extractors.pof(1, Int64)
    key_id = Extractors.pof(1, Int64).from_key()
    fields = MultiExtractor([key_id, balance])
    values = await cache.invoke(key, Processors.extract(fields))
    changed = await cache.invoke(key, Processors.update(PofUpdater(1), Int64(43)))

Pass a single index or a sequence of 1 to 64 indexes, each from 0 through
2147483646. For a list of Accounts, ``[0, 1]`` selects the first Account's
balance. ``Extractors.key(balance)`` and ``balance.from_key()`` both target the
binary key directly. A key delegate and later steps in a chain operate on
materialized objects, so a binary path must have access to the original entry.

Specify ``str``, ``bool`` or one of ``Int16``, ``Int32``, ``Int64``, ``Float32``,
``Float64``, ``Octet`` and ``Binary`` from ``coherence.pof`` for the expected
result. A compact 1 reads as ``Int32(1)`` by default and ``Int64(1)`` with
the Long hint. A missing property reads as ``None`` without a hint and
``Int32(0)`` with the Integer hint. Extracting the balance of a missing
entry returns ``None``. JSON sessions reject binary paths locally. A POF
session against Java storage reports the server error.

Both protocols were tested on the five gRPC release lines above, including
27.01-SNAPSHOT build 69. The 31 supplemental
`Java path fixtures <https://github.com/oracle/coherence-js-client/blob/84abcb3f864aef64305e69a169447e4a1b872b6e/test/pof/PathFixtures.java>`_
are shared with the JS client. The interop suite regenerates them and
checks the output against ``tests/fixtures/pof/PathFixtures.hex``. To reproduce
with a Coherence classpath in ``CP`` and an empty output directory in ``OUT``,
run the following from the repository root.

.. code-block:: bash

    javac -proc:none -cp "$CP" -d "$OUT" tests/fixtures/pof/PathFixtures.java
    java -cp "$OUT:$CP" grpc.client.interop.PathFixtures | cmp - tests/fixtures/pof/PathFixtures.hex

The nine supplemental
`Java comparator fixtures <https://github.com/oracle/coherence-js-client/blob/efae14cfc366fe8e8cd0bc9081b38365fd058dec/test/pof/ComparatorFixtures.java>`_
from JS complement the five comparators in ``ControlFixtures.java``. The same
interop suite checks the Java bytes on every line. For sorted queries,
the suite checks the proxy JAR for the sorting fix before asserting signed
and duplicate values, null placement and Account ordering with ties.

The suite also starts a separate cluster with two storage members. Both
members must agree on the primary, backup and ownership version of every
partition before the first query. Java checks that each member owns five
of the ten test keys. The suite checks query plans before and after
index creation, after updates on each owner and after removal. For POF it
compares each partial result with an independent JSON observer on the same
cache, matching partition masks, steps, indexes and candidate counts.
Durations and reported memory usage can vary between requests. The tests
also check the actual result keys and require ownership to stay unchanged.

A separate transfer test starts with one owner. JSON and POF clients issue
equality and range queries against an ordered balance index while a second
member takes ownership of partitions. The test checks every returned key set
and requires a transfer notification during each series of queries. After
ownership settles, it checks both members' indexes, query plans, updates and
removal for four histories. These cover keeping the index, removing the last
index, reading once without an index, and writing without reading.

`Coherence #244 <https://github.com/oracle/coherence/issues/244>`_ can cause
``TRACE`` to report an extra scan on the original member after index removal
or an unindexed read. Only the known affected Java class hashes allow that
result. The scan counts must match the original member's remaining keys and
both members must have complete indexes for the partitions they own. New
class hashes require direct lookups. To require direct lookups on any build,
run the following with the pinned Java fixtures directory and a file
containing the Coherence classpath.

.. code-block:: bash

    PYTHONPATH=src:. python tests/scripts/pof-interop.py "$FIXTURES" "$CLASSPATH_FILE" --transfer-only --strict-index

Recording a query
-----------------

Both protocols support standalone ``Aggregators.record()`` with a POF filter.
Use ``RecordType.EXPLAIN`` (the default) for the server's estimate and
``RecordType.TRACE`` to measure how many candidates each step retains.
A POF session returns an immutable ``QueryRecord``. A JSON session continues
to return a dictionary. No observer session is needed in application code.

.. code-block:: python

    from coherence import Aggregators, Filters
    from coherence.aggregator import QueryRecord, RecordType
    from coherence.pof import Int64

    predicate = Filters.greater("balance", Int64(42))
    report = await cache.aggregate(Aggregators.record(RecordType.TRACE), filter=predicate)
    assert isinstance(report, QueryRecord)
    for partial in report.results:
        for step in partial.steps:
            print(step.filter, step.key_set_size_pre, step.key_set_size_post)
            for lookup in step.index_lookup_records:
                print(lookup.extractor, lookup.index, lookup.ordered)

A partial covers the partition IDs in ``partial.partitions``. Several members
can contribute to the same partial. Each step retains its nested
``sub_steps``, efficiency, duration in milliseconds and lookup descriptions.
Java can report -1 for an unavailable measurement. An absent index has
``index=None``. A lookup can be followed by a scan of its remaining candidates.
Keep those counts separate to avoid counting the same entries twice.
Use ``keys`` or ``entries`` separately to obtain the matching rows.

The client accepts the built-in version-zero Java records from
``RecorderFixtures.java``, including empty, full, gap and bitset partition
masks. Partials must have consistent, disjoint masks with at most 100,000
partitions in the service. Malformed reports and replies for the wrong
mode raise a POF error. Explicit key sets and embedding a recorder in
another aggregator are unsupported.

Related Java controls
~~~~~~~~~~~~~~~~~~~~~

* Numbered pagers use Java ``LimitFilter`` (type 78) with offsets only.
  They require server fixes #228 and #248. Anchor-based navigation is
  unsupported. Single-stream batches and unfiltered ``by_page=True`` use
  separate query paths.
* Java ``PartitionedFilter`` (type 202) selects an explicit partition set.
  ``in_partitions`` encodes the actual service count and selected IDs as an
  empty, sparse, dense or full Java ``PartitionSet`` (type 171). These inputs
  are separate from the diagnostic masks returned by ``QueryRecorder``.
  Recording does not accept this filter, ``associated_with`` or ``for_keys``.
* Portable processor and aggregator results are limited to the mapped
  controls in the support table. The client rejects unsupported builders
  before dispatch. It does not retry with JSON or load classes from the wire.

Result and control limits
-------------------------

* Reads and previous-value results use the selected serializer. Typed null
  and a miss can both produce ``None``. Use ``get_or_default`` with a unique
  default to distinguish them on a read. A miss is absent from bulk results.
  Entries and bulk processor results carry a key and value in ``MapEntry``.
  Query keys and values produce individual items. Use ``by_page=True`` for
  unfiltered traversal. A filter or comparator selects a query stream.
* Both typed and encoded ``read_bundler()`` handles bypass near caches.
  Each ``get()`` returns a detached ``ReadResult``. Its ``present`` flag
  distinguishes an omitted entry from a stored null.
* Direct encoded reads bypass the handle cache unless you configure
  ``NearCacheOptions(mode="invalidate", encoded=True, high_units=1000)``.
  In that mode only encoded reads use the front. A stored null is a ``PofFrame``
  containing ``15 64``. On the converting v1 path, a first insert can also
  return this frame for the previous value. Never infer prior membership
  from that response. For an independent framed reader, use
  ``await cache.encoded().near()``. Its capacity and lifetime are separate
  from those of ``await cache.near()`` and any handle configuration.
  See :doc:`caches` for ownership and invalidation. A JSON handle rejects
  ``encoded()`` with ``OperationNotSupportedError``.
  Full listeners and views on the handle prevent encoded writes. Events
  use the parent serializer.
* ``Processors.extract`` returns the extracted POF type. In the fixture,
  Account.balance yields ``Int64`` and ``Aggregators.count`` yields ``Int32``.
  Use explicit numeric widths for operands. Refer to :ref:`native-pof` for
  scalar, collection, portable record and key constraints. Unknown codecs,
  reserved control IDs supplied as application objects and unsupported nested
  controls fail locally.
* ``min`` and ``max`` preserve the extracted scalar type with natural order
  or an explicit value comparator. ``sum`` and
  ``average`` return Python ``Decimal``, preserving the scale and all digits
  sent by Java. These four return ``None`` when there are no non-null values.
  Java converts primitive numbers through ``doubleValue()`` before decimal
  aggregation. For example, summing Long values ``2**60 + 1`` and ``2**60``
  returned ``2**61``. Use care above 53 bits of integer precision.
  Use ``long_sum`` to retain that low bit. Decimal aggregate results decode
  as ``Decimal``. Use ``pof.BigDecimal`` for a decimal cache value.
* ``decimal_min`` and ``decimal_max`` compare numbers after the same Java
  decimal conversion and return ``Decimal`` or ``None``. They require POF,
  including in priority, composite and grouped requests. See
  :doc:`aggregation` for scale, precision and tie behavior.
* The explicit Long and Double operations in :doc:`aggregation` return
  ``pof.Int64`` and ``pof.Float64`` respectively, or ``None`` when no
  non-null values match. These result types also apply inside composite,
  grouped and priority aggregations.
* ``distinct`` and ``top(n)`` return lists. Distinct order is unspecified.
  ``reduce`` maps cache keys to projections and ``group_by`` maps hashable
  group keys to results, optionally filtered with a predicate on each result.
  ``group_by_multi`` returns rows of ordered tuple labels and child results.
  See :doc:`aggregation` for examples of compound groups and ``top_values_by``.
  Empty inputs yield empty containers. ``and_then`` produces an ordered list
  and ``priority`` keeps the wrapped result shape. For example,
  ``Aggregators.count().and_then(Aggregators.sum("balance"))`` returns
  ``[Int32(0), None]`` for an empty cache. See ``AggregationFixtures.java``
  and ``tests/aggregation_controls.py`` for wire and live examples.
* Use ``Processors.increment(None, Int32(1))`` for a whole Integer value,
  or specify a property name, ``PropertyManipulator`` or ``CompositeUpdater``.
  Increment and multiply return the updated number by default. Their post
  flags request the previous number. Supply boxed numbers of the right Java
  width. ``update`` accepts a property path or a universal or composite updater.
  Java must provide a compatible property and allow access to it.
* ``nop`` returns true. ``touch`` and ``preload`` return ``None``.
  ``when`` guards one processor with a predicate and ``and_then`` returns
  results in execution order, including nulls. Conditional put and remove
  can return the current value when their condition fails. Bulk results
  can omit keys, including successful writes. Select keys explicitly when
  using ``conditional_put_all`` or ``versioned_put_all`` for inserts.
* For versioned puts register the value class with
  ``PofContext.register(..., versionable=True)`` only if the Java class
  implements ``com.tangosol.util.Versionable``. The server checks and advances
  the application's version indicator. This is independent of the schema
  version. See ``tests/processor_controls.py`` for a bulk conflict and
  successful insert in one call. This fixture uses POF storage only.
* A bulk invocation can partially apply before an error. Do not assume an
  empty result proves success or retry non-idempotent operations blindly.
  On CE 26.10, a v0 integer increment over mixed integer and string entries
  returned OK with no rows even after one update committed on POF storage.
  The equivalent v1 request reported an error. With Java storage the service
  rejected the serialized exception in the test configuration. Keep target
  types compatible and check stored values after ambiguous outcomes.
* A single ``put`` supports expiry on both protocols. On the five CE lines,
  a v1 bulk write with a positive TTL could store nulls while reporting
  success. Presence and expiry checks alone missed the corruption. The
  client requires :ref:`verified-v1-expiry` for nonzero v1 bulk TTLs,
  including -1, in every format. Default bulk writes remain available. See
  `Java #234 <https://github.com/oracle/coherence/issues/234>`_.
  The v0 tests verified the stored values as well as expiry.
* On v1, ``put_if_absent`` requires conditional qualification for a nonzero TTL,
  including ``-1`` and nonzero defaults inherited from the cache handle.
  Explicit ``ttl=0`` selects the server default. Affected proxies accepted
  a conditional insert without applying its TTL. See
  `Java #235 <https://github.com/oracle/coherence/issues/235>`_.
  On v0 the requested conditional expiry is sent to the server.
* A comparator requires a filter. Use ``Filters.always()`` for all rows.
  **Blocked on older proxies** — v0 may compare binary bytes or reject
  property extraction, and v1 may return unsorted rows on matching POF
  storage. Deploy a server containing the
  `Java sorting fix <https://github.com/oracle/coherence/issues/228#issuecomment-8105830584>`_
  before relying on order. Build 66 predates it. Build 69 passed the extended
  ordering checks on v0 and v1 with both storage formats. The client preserves
  the returned order and cannot detect a silently unordered result.
* ``Filters.for_keys`` is valid only as the outer query filter.
  ``MapEventFilter`` is for subscriptions. In a continuous view the predicate
  is the underlying membership condition. The view constructs both event
  masks and owns its subscriptions.
* Unsupported extensions include scripts, arbitrary method invocation
  and the optional HNSW module. Existing JSON support remains subject to
  server aliases and policy.

Vector search
-------------

Use a POF session with CE vector support. Both gRPC protocols were tested on
15.1.1-0-6, 26.1.0-0-0, 26.10 and 27.01-SNAPSHOT build 68 with POF and Java
storage. The 14.1.2 core lacks the AI records. The client cannot discover the
server registry on v0. It propagates server errors without switching formats.

.. code-block:: python

    from coherence.ai import BinaryQuantIndex, DocumentChunk, FloatVector, SimilaritySearch

    query = FloatVector([1.0, 0.0])
    await cache.put("first", DocumentChunk("one", vector=query))
    index = BinaryQuantIndex("vector")
    await cache.add_index(index)
    try:
        rows = await cache.aggregate(SimilaritySearch("vector", query, 1))
        for row in rows:
            print(row.key, row.distance, row.value.text)
    finally:
        await cache.remove_index(index)

* ``FloatVector`` components round to finite binary32. ``ByteVector`` uses
  Java signed bytes. ``BitVector`` uses little-endian BitSet bytes, discards
  high zero padding and counts dimensions in 64-bit words. Search requires
  nonempty query and stored vectors of the same type and dimension.
* Store vectors directly and search with ``Extractors.identity()``, or store
  version-zero ``DocumentChunk`` values with string-keyed metadata and an
  optional float vector. Use explicit POF widths for numbers in metadata.
  Use scalar or registered keys. Results preserve typed keys, values,
  server order and double distances, including a zero omitted on the wire.
* Cosine, inner product and squared L2 are supported with one exception.
  CE 15.1.1-0-6 gave incorrect squared L2 distances for signed bytes.
  Python rejects ``ByteVector`` with ``L2SquaredDistance`` on both protocols,
  including newer servers, because v0 supplies no version for a safe cutoff.
* Use ``brute_force=True`` for exact comparisons. A binary quantization
  index can trade recall for speed. HNSW needs a separate module and POF
  registration 959 outside the tested classpath and is rejected locally.

Move one cache from JSON to POF
-------------------------------

Start with a disposable cache in a scope configured on the server. The S2
fixture uses the default scope, a POF-backed cache named ``pof-...``, the
JSON alias ``account`` and Java type 10002 version 2. Its Python model
defines field indexes independently of declaration order.

.. literalinclude:: ../tests/pof_types.py
   :language: python
   :start-at: from dataclasses import dataclass
   :end-before: @dataclass(frozen=True)

The following check writes a new key. Run it with one writer, using a fresh
cache name. Pass the same server scope to both sessions. Register the JSON
alias once when the application starts.

.. code-block:: python

    from coherence import Options, Session
    from coherence.serialization import proxy

    proxy("account")(NewAccount)

    async def check_rollout(address, scope, fresh_name):
        old = await Session.create(Options(address=address, scope=scope))
        try:
            options = Options(
                address=address, scope=scope, ser_format="pof", pof_context=new_context()
            )
            native = await Session.create(options)
            try:
                legacy = await old.get_cache(fresh_name)
                typed = await native.get_cache(fresh_name)
                first = NewAccount("EUR", 42, "Ada")
                second = NewAccount("EUR", 43, "Ada")
                await legacy.put("a", first)
                assert await typed.get("a") == first
                previous = await typed.put("a", second)
                assert previous == first
                assert await legacy.get("a") == second
                assert await typed.size() == 1
            finally:
                await native.close()
        finally:
            await old.close()

.. warning::

   Check each application shape separately. On CE 26.10 and 27.01 build 66,
   a JSON write of ``[1, 2]`` to POF storage succeeded but the proxy could
   not convert the stored list back to JSON. In this case v0 bulk reads
   omitted an existing key, v1 reported an error, and full listeners could
   miss the invalidation needed by a shared near cache. Overwrites and
   removes could commit even though the caller received an error. Verify
   the stored state before retrying. See
   `Java #233 <https://github.com/oracle/coherence/issues/233>`_.

For a production rollout, verify the key schema and partition identity
first. Start with a read-only comparison, then enable a small set of
writers. Retain the JSON session as a rollback path only for types with
lossless mappings in both directions. A JSON rewrite can discard future
portable properties. Test version changes using the evolvable model in
:doc:`serialization`. A serializer change on a client does not change the
storage serializer or migrate existing data.
