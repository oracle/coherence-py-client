..
   Copyright (c) 2022, 2027, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Querying
========

Being able to store and access data based on a key is great, but sometimes
you need more than that. Coherence allows you to query on any data attribute
present in your data model, and even allows you to define your own query
filter if one of the built-in ones doesn't fit the bill. If you defined an
index for a given query attribute, it will be used to optimize the query
execution and avoid unnecessary deserialization.

See the utility class `Filters <api_reference.html#filters>`_ for the
filters supported out-of-the-box by this client.

The following example demonstrates various querying operations
against a `NamedMap`:

.. literalinclude:: ../examples/filters.py
    :language: python
    :emphasize-lines: 40-41, 46, 50, 55
    :linenos:

* Lines 40-41 - insert twenty random Hobbits
* Line 46 - find all Hobbits, including their associated key, between the age of 17 and 21
* Line 50 - find all Hobbits, including their associated key, between the age of 17 and 30 that live in Hobbiton
* Line 55 - find all Hobbits, including their associated key, between the age of 17 and 25 that live in Hobbiton or Frogmorton

Conditional indexes and task priority
-------------------------------------

A conditional index covers entries matching a predicate. Keep the wrapper
for removal, including the forward-index option. An ordered partial index
can still require a scan. Use QueryRecorder TRACE to check the candidates.

.. code-block:: python

   from coherence import Extractors, Filters, Processors
   from coherence.aggregator import Schedule, Timeout

   identity = Extractors.identity()
   # Use pof.Int32(10) for a POF cache of Java Integers.
   predicate = Filters.greater(identity, 10)
   index = Extractors.conditional(predicate, identity, forward_index=True)
   await cache.add_index(index, ordered=True)
   try:
       query = Filters.priority(predicate, request_timeout=2000,
                                scheduling_priority=Schedule.FIRST)
       keys = [key async for key in await cache.keys(query)]
   finally:
       await cache.remove_index(index)

   task = Processors.priority(Processors.extract(identity),
                              execution_timeout=Timeout.NONE)
   value = await cache.invoke("a", task)

``Filters.priority`` and ``Processors.priority`` configure server scheduling
and execution and request timeouts in milliseconds. Zero uses the server
default. ``Timeout.NONE`` (-1) disables the corresponding server timeout.
The client's RPC deadline still applies. The scheduling options are
``Schedule.STANDARD``, ``Schedule.FIRST`` and ``Schedule.IMMEDIATE``.


Stopping a query early
----------------------

On both protocols, ``keys()``, ``entries()`` and ``values()`` return a
single-consumer ``QueryIterator``. Use ``contextlib.aclosing`` when a loop
can exit early. A bare ``break`` does not close an async iterator.

.. code-block:: python

    from contextlib import aclosing

    async with aclosing(await cache.entries(by_page=True)) as rows:
        async for entry in rows:
            if entry.value is not None:
                print(entry.key, entry.value)
                break

Calling ``await rows.aclose()`` more than once is safe. It discards unread
rows and any pending error, ends a waiting read, and prevents another page
from being requested. Cancelling a task during a read also closes the
iterator and propagates ``CancelledError``. On v0 the client cancels the
dedicated RPC. On v1 it detaches the request from the shared stream.
An in-flight write can finish and late replies are ignored. Other requests
and the cache stay active.

Normal iteration preserves duplicates and nulls and delivers received
rows before a terminal error. Paged traversal is available for unfiltered
queries without a comparator. The next page is fetched on demand.

Batch a filtered query
----------------------

Use ``entry_pages``, ``key_pages`` or ``value_pages`` to group one result stream
into lists. Each list contains at most the specified positive page size.
This runs a single query. On gRPC, entries and values also accept a
comparator and a short batch can precede a terminal error. On native
Extend, batches use ordinary Query 41 transfers in server order. A batch
can span several replies. An interrupted transfer discards the incomplete
batch. Both transports share one deadline across the stream, including
consumer pauses. Cancellation or timeout discards a partial batch.
Consume to completion to confirm success.

.. code-block:: python

    from contextlib import aclosing
    from coherence import Filters

    active = Filters.equals("active", True)
    async with aclosing(await cache.entry_pages(50, active)) as batches:
        async for batch in batches:
            print([entry.key for entry in batch])

.. _ordered-query-pages:

Read ordered pages on one connection
------------------------------------

Use ``cache.ordered_pages`` to fetch matching entries in a global server
order. Each page contains up to ``page_size`` key/value pairs. A mapped null
is an entry with value ``None``. The server keeps the last rank and key so
the next fetch can continue even if the last entry has been deleted.

.. code-block:: python

    from coherence import Filters
    from coherence.comparator import ExtractorComparator

    async with cache.ordered_pages(
        50,
        target="entry",
        comparator=ExtractorComparator("price"),
        descending=True,
        filter=Filters.equals("available", True),
    ) as pages:
        async for page in pages:
            for entry in page:
                print(entry.key, entry.value)

Choose ``target="key"`` or ``target="value"`` for Java natural ordering
(null first ascending), or supply a comparator for that target. With
``target="entry"`` a comparator is required. Java compares immutable entries
and uses ``compareEntries`` for a ``QueryMapComparator``. The server breaks ties
by ascending undecorated storage binary key, even with ``descending=True``.
This can differ from the order of the decoded keys.

The client encodes the filter and comparator when you create the cursor.
The first read opens a dedicated gRPC v1 stream and negotiates CacheService 3.
One fetch may be active at a time. A short page can have a successor. The
client validates each response and waits for its matching completion before
returning the page. Empty results yield no pages. Exhaustion releases the
query. Use ``async with`` or ``await pages.aclose()`` when stopping early.

* ``page_size`` accepts 1 through 1,000 rows. ``byte_limit`` accepts 256 through
  1,048,576 bytes (default 1 MiB) including the encoded page metadata. An
  oversized first row fails the fetch. The encoded definition is limited to
  64 KiB.
* ``timeout_millis`` bounds each server selection from 1 through 30,000 ms
  (default 10,000). The Python request timeout also bounds each call. The
  server expires the entire traversal 120 seconds after admission.
* Each fetch scans the current data. Changes can move rows across the
  anchor, causing omissions or repeats. Traversal is forward only and
  weakly consistent. There is no snapshot or reverse navigation.
* Failure, timeout, cancellation, cache release, destruction, observed
  truncate or lost connection ends the cursor. A successful local truncate
  invalidates it even if the notification is delayed. Start a fresh query
  explicitly if needed. The client never replays or migrates a continuation.

Deployment requirements
~~~~~~~~~~~~~~~~~~~~~~~

Verify the proxy **and every storage owner** for
`Java query pages <https://github.com/oracle/coherence/issues/265#issuecomment-8291907999>`_.
The three qualified development builds are CE 26.1 build 76, CE 26.10 build
81 and main build 102. Each was checked with JSON and POF clients against
both Java and POF storage. Treat support in a release or another deployment
as a separate qualification. The proxy checks owner support on each fetch.

``session.capabilities.supports("ordered_pages")`` describes the client
adapter. gRPC v0, native Extend and older CacheService negotiations raise
``OperationNotSupportedError``. There is no fallback to a different query.
Owner refusals can have generic error text on these builds
(`Java #280 <https://github.com/oracle/coherence/issues/280>`_). Handle
failure independently of that text. The separate capability and guard
protocol in `Java #266 <https://github.com/oracle/coherence/issues/266>`_
is outside this API.

Navigate numbered pages
-----------------------

Use ``entry_pager``, ``key_pager`` or ``value_pager`` for zero-based navigation
on either transport. For native Extend, see :ref:`native-numbered-pages`.
For gRPC, use these helpers only on deployments
verified to include both `Coherence #228 <https://github.com/oracle/coherence/issues/228>`_
and `#248 <https://github.com/oracle/coherence/issues/248>`_. Older proxies
may fail, lose ties or return cumulative prefixes. The client does not
infer these capabilities from a version label.

.. code-block:: python

    from coherence.comparator import SafeComparator

    pager = cache.entry_pager(50, active, SafeComparator("lastName"))
    first = await pager.next()
    third = await pager.page(2)
    second = await pager.previous()

The pager copies a continuous-view predicate (default all) and optional
value comparator at creation. Each call runs a fresh server ``LimitFilter``
query with its own deadline. Keys use server order. There is no snapshot
across calls. Writes, partition transfers and tied ranks can cause repeats
or omissions. On gRPC use a unique secondary sort field when possible.

Only one request may run at a time. The position changes only after a
complete, successful page. Failure, cancellation or an oversized response
discards the attempted page. After a short page, ``next()`` returns an empty
list until ``page()`` or ``previous()`` succeeds. Going before page zero or
beyond the signed Java integer offset range raises ``ValueError``.
Call ``await pager.aclose()`` when finished. A request already in flight
may complete, but its page is discarded.

.. _native-numbered-pages:

Numbered pages on native Extend
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use a pass-through POF proxy with POF storage. Python freezes the selection
when creating the pager. A key pager requests keys only. Unordered entry
and value pagers follow the same server selection rules.

.. code-block:: python

    from contextlib import aclosing
    from coherence import Filters
    from coherence.comparator import SafeComparator

    async with aclosing(cache.entry_pager(50, Filters.always(), SafeComparator())) as pager:
        first = await pager.next()
        third = await pager.page(2)
        second = await pager.previous()

Each call uses a fresh deadline and a single Query 41 exchange. Unordered
pages carry the returned ``LimitFilter`` member and offset cookie on the
same channel. ``page(0)`` clears this state and starts again. A truncate
acknowledgement, observed peer truncate or connection loss invalidates
prior navigation. Restart at zero on an active cache. After release or
destroy, acquire a new handle and pager. Closing the pager drops local
state. There is no remote cursor to release.

For ordered entries or values, use ``SafeComparator()`` for ascending
order with nulls first, or ``InverseComparator()`` for descending order
with nulls last. Apart from mapped nulls, use one scalar type per query
(boolean, string, POF Int32 or POF Int64). Strings follow Java UTF-16
ordering. Property, chained and custom comparators are unsupported.
Ascending ``SafeComparator(null_first=False)`` is also rejected because
the server can still include nulls in the first candidate set and omit
required values.

Like Java's remote Extend client, Python sorts the returned candidates
locally and slices by offset. Equal ranks keep their encounter order in
that reply. Even a small late page can require many candidates. Ties or
changes between calls can move keys across page boundaries. For a
deterministic key tie-break within one bounded result, use
``entries_by()`` instead.

A page request allows up to 1,048,576 rows, a 16 MiB frame per direction
and 64 KiB of filter cookie. For ordered queries the requested prefix
``(number + 1) * page_size`` must fit the row limit. The supported
pass-through profile returns null top and bottom anchors. Unexpected
anchors or an ordinary transfer cookie in a numbered reply fail the
query. These pages are weakly consistent and do not support the gRPC
``ordered_pages`` cursor or resumption after reconnect.

Query selected partitions
--------------------------

Use ``predicate.associated_with(key)`` or
``Filters.associated_with(predicate, key)`` as the outermost filter for
``keys()``, ``entries()`` or ``values()``. The service applies the predicate
in the partition of the anchor key, even when that key has no mapping.
Other keys can share a partition. Include an equality check when you need
only entries for a particular parent.

.. code-block:: python

    orders = Filters.equals("customer", "Ada").associated_with("Ada")
    async for order in await cache.values(orders):
        print(order)

This example assumes orders are stored in the partition of their customer.
The query does not change where keys are stored. Use the same anchor type
you would use for a lookup, including numeric widths in POF. See
:doc:`pof-support` for custom key routing.

If you know the service's partition count and the IDs you want, use
``predicate.in_partitions(partition_count, ids)`` or
``Filters.in_partitions(predicate, partition_count, ids)``. Supply the
configured count for the cache service. Member count and the number of
partitions you want to read are different quantities.

.. code-block:: python

    async def selected_orders(cache, service_partition_count):
        open_orders = Filters.equals("status", "open")
        scope = open_orders.in_partitions(service_partition_count, [0, 2])
        async for entry in await cache.entries(scope):
            yield entry

The count must be an integer from 1 through 65,535. The filter copies
the IDs at construction. Each must be a unique integer from zero through
the count minus one. An empty iterable selects nothing. The client can
check those bounds locally but cannot verify your service configuration.
Use ``Filters.always()`` to read all entries in the chosen partitions.
The masks in a ``QueryRecorder`` result describe a completed query.

Use one partition restriction as the outermost filter on ``keys``,
``entries`` or ``values``. It cannot be nested, combined with ``for_keys``,
or used for events, continuous views, processors or aggregations.
A partition can move between members. Separate calls can observe
different states during redistribution or writes and provide no snapshot
or stable row order.

Some v0 proxies repeat matching rows. For these partition queries only,
v0 remembers each returned key frame until the iterator is discarded
and streams values through the entries RPC so equal values from different
keys are preserved. v1 uses the regular query streams.

Range boundaries
----------------

``Filters.between("age", 17, 21)`` and the direct ``BetweenFilter`` constructor
now include both 17 and 21 by default. Earlier Python versions excluded
each endpoint whose flag was omitted. To preserve the previous open range,
use ``Filters.between("age", 17, 21, False, False)``. For ages 17 through 20,
use ``Filters.between("age", 17, 21, include_upper_bound=False)``.

LIKE patterns
-------------

``Filters.like("code", "0%")`` matches strings starting with the digit zero,
including ``"0"`` and ``"012"``. The wildcard ``%`` matches zero or more
characters and ``_`` matches exactly one. To match a literal underscore,
use an explicit escape, for example ``Filters.like("code", "A!_%", escape="!")``
for strings starting with ``"A_"``.

Both ``Filters.like`` and ``LikeFilter`` now use Java's no-escape default.
Earlier Python versions used the digit zero as the escape. To keep that
behavior, pass ``escape="0"`` to the factory or ``escape_char="0"`` to the
constructor. With that setting, the pattern ``"0%"`` matches a literal
percent sign.

Ordering query results
----------------------

On gRPC, pass a comparator to ``entries()`` or ``values()`` with a filter. Use
``Filters.always()`` to include every row. This example orders accounts
by increasing balance, breaking ties by owner in reverse order.

.. code-block:: python

    from coherence import Filters
    from coherence.comparator import ChainedComparator, ExtractorComparator, InverseComparator

    order = ChainedComparator([
        ExtractorComparator("balance"),
        InverseComparator("owner"),
    ])
    async for entry in await cache.entries(Filters.always(), order):
        print(entry.key, entry.value)

``ExtractorComparator`` accepts a dotted path such as ``"account.balance"``
or a value extractor. Key and binary POF extractors need the original entry
and cannot be used here. A chain takes a nonempty sequence of comparators.
Add a final tie-breaker if you need a particular order among equal ranks.

Use ``SafeComparator()`` for natural order with nulls first,
``SafeComparator(null_first=False)`` for nulls last, or ``InverseComparator()``
for reverse natural order. Both classes also accept a property name or
another comparator. For an ordered index, pass ``ordered=True`` and a
comparator for the extracted index values to ``add_index()``.

The server orders the results. Older proxies without the
`sorting fix <https://github.com/oracle/coherence/issues/228>`_
can misorder rows, lose duplicate values or reject property comparisons.
The client streams the rows as received.

Local continuous query views
----------------------------

For repeated reads of a complete filtered result, open a view on an existing
cache. In this example the cache contains integer values serialized as JSON.

.. code-block:: python

    from coherence import Extractors, Filters

    predicate = Filters.greater(Extractors.identity(), 10)
    async with await cache.view(predicate, max_entries=10_000, max_dirty_keys=1_000) as view:
        if await view.contains_key("a"):
            print(await view.get("a"))
        print(await view.size())
        for entry in await view.snapshot():
            print(entry.key, entry.value)

See :doc:`view-contracts` for the differences from Java and Extend and
the limits of guarded writes.

The view copies its predicate when it opens. The initial query, both event
subscriptions and subsequent repairs use that same predicate. You can
combine comparisons with ``like``, ``regex``, ``present``, ``contains``,
``contains_any`` and ``contains_all``. For example, this view selects keys
starting with ``order_``, treating the underscore as a literal.

.. code-block:: python

    predicate = Filters.like(Extractors.key(), "order!_%", escape="!")
    async with await cache.view(predicate) as orders:
        print(await orders.size())

Use identity, property or chained property extractors on values or keys.
POF paths on the value or key require a POF session and POF storage.
For example, use ``Extractors.pof(1, pof.Int64).from_key()`` to compare a
Long property of a portable key. Use the same typed operands as in a
backing query. Method calls, arbitrary predicates, event filters, partition and key-set
restrictions and paging filters cannot be used as view predicates.

Opening waits for the removal and upsert subscriptions, a full server query
and any rechecks needed for keys that changed during loading. The request
timeout covers this entire sequence. No partial result is returned on failure.
``max_entries`` bounds the number of matching rows. ``max_dirty_keys`` bounds
distinct keys awaiting recheck, including those in a query. Restricted queries
use batches of up to 256 keys under one deadline. POF restrictions preserve
the wire identity of scalar and registered keys, including distinct numeric
widths. A registered key must round-trip through its binding without changing
its identity or encoded bytes.

JSON restrictions support strings, booleans and signed 32-bit integers.
For other JSON keys or data-only POF ``UserType`` records, the view scans the
filtered result once for the entire batch and keeps only the requested keys.
A failed or incomplete query never triggers this fallback or publishes a
partial result.

After opening, snapshot reads are local and eventually consistent. They use the last
complete result while the server rechecks changed keys. Once all chunks in a
batch succeed, clean answers are published together. Keys that changed again
keep their previous values until a subsequent check. Use a fresh server
query when you need the current backing result. ``contains_key`` distinguishes
an absent entry from a stored ``None``. Values and snapshots are copied.
A snapshot is a tuple of ``MapEntry`` objects so keys such as ``True`` and
``1`` can remain distinct.

Reading through a view
~~~~~~~~~~~~~~~~~~~~~~

Every view can query its backing cache directly. These requests apply
the predicate frozen when the view opened. They bypass near caches and
leave the local image alone. A projected or extracted view returns the
original **source values**. A keys-only view retains no additional values.

.. code-block:: python

    large = Filters.greater("amount", 100)
    pending = Filters.equals("status", "pending")
    async with await cache.key_view(large) as orders:
        row = await orders.get_from_source("order-42")
        if row is not None:
            print(row.key, row.value)
        rows = await orders.get_all_from_source(["order-42", "order-19"])
        waiting = await orders.entries_from_source(pending)
        total = await orders.aggregate_from_source(Aggregators.sum("amount"), filter=pending)
        selected = await orders.aggregate_from_source(Aggregators.count(), keys=["order-19"])

A single lookup returns a ``MapEntry`` for a match, even for a stored
null. It returns ``None`` if the key is absent or excluded. Bulk lookups
return an ordered tuple of matches, keeping the first request for each
serialized identity. An empty iterable performs no lookup. Requests use
up to 256 keys per chunk under one deadline. If a key cannot be embedded
safely in a restriction, the client scans the filtered result once and
keeps only requested matches. Writes may be visible between chunks.

Use ``entries_from_source()`` for all matching rows in server order.
An optional extra predicate must be a supported view predicate. The
view's entry and byte limits apply independently to the distinct keys
requested and to the staged entries. A failed chunk, timeout, close or
change of generation discards the answer. Wait for readiness after a gap.

``aggregate_from_source()`` runs a single server reduction. Omit both
selectors for all members, or specify either an extra filter or an
iterable of keys. Repeated keys contribute once. An empty iterable
uses a never-matching filter so the server computes its own empty result.
Unsafe restrictions, including JSON keys outside strings, booleans and
signed 32-bit integers, fail locally. Existing aggregator restrictions
and server errors still apply.

.. _guarded-view-writes:

Guarded writes through a full view
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Both gRPC and native Extend support these policies. For example, an Extend
session with POF values can require a current match and return the previous
mapping in one entry operation.

.. code-block:: python

    from coherence import Extractors, Filters, pof

    positive = Filters.greater(Extractors.identity(), pof.Int32(0))
    async with await cache.updating_view(positive) as accounts:
        result = await accounts.put_returning("west-42", pof.Int32(0), ttl=0)
        if result.applied:
            print(result.previous)

Choose which entry the predicate should test. Each factory freezes the
predicate when the view opens. Ordinary, keys-only and projected views
remain read-only. A successful write can precede the corresponding local
change. The local snapshot never decides whether to apply a mutation.

* ``writable_view(predicate)`` tests the **key**. A matching key can be
  inserted or replaced, including with ``None``. Use comparisons on
  ``Extractors.key()``, key properties or chains, constant ``always()`` or
  ``never()`` filters and logical combinations of these. Key-targeted POF
  paths require POF sessions and POF storage.
* ``updating_view(predicate)`` tests the **current entry** on storage.
  A put requires a present match and can move it out of the view. Missing
  or excluded entries stay unchanged. A mapped ``None`` is present and
  qualifies when the predicate accepts it, as ``Filters.present()`` does.
* ``proposed_view(predicate)`` tests the **new value** independently of
  the old one. It can insert a missing entry or replace an excluded or
  null mapping. The client validates the immutable value before dispatch.
  Storage checks any key condition while applying the write.

For example, these JSON views use the same predicate with different
write policies. The first can reduce an existing positive balance to zero.
The second can open an account with a positive balance.

.. code-block:: python

    positive = Filters.greater(Extractors.identity(), 0)
    async with await cache.updating_view(positive) as current:
        changed = await current.put("west-42", 0)

    async with await cache.proposed_view(positive) as proposed:
        accepted = await proposed.put("west-43", 10)

    west = Filters.like(Extractors.key(), "west-%")
    async with await cache.writable_view(west) as orders:
        decisions = await orders.put_all([("west-42", 8), ("east-42", 5)])
        assert decisions == (True, False)

For scalar proposals, combine comparisons and ``is_in`` on
``Extractors.identity()`` with AND or OR. Use one scalar type throughout,
either strings in Java UTF-16 order or signed 32-bit integers
(``int`` for JSON and ``pof.Int32`` for POF). Join optional key guards
with AND outside the value expression. For instance, use
``allowed_values.And(allowed_keys)``. Mixing key and value tests in
a disjunction raises an error.

Use ``record=True`` to test direct fields in the serialized proposal.
For JSON, use plain records with string or signed 32-bit integer fields.

.. code-block:: python

    rule = Filters.greater("score", 2).And(Filters.equals("team", "east"))
    async with await cache.proposed_view(rule, record=True) as scores:
        result = await scores.put_returning("a", {"score": 4, "team": "east"})
        if result.was_member:
            print(result.previous)

For a registered POF record on POF storage, use a single property index
and an explicit field type, for example ``Extractors.pof(0, pof.Int32)``.
Use the same schema across clients. Supported field types are ``str``,
``pof.Int32`` and ``pof.Int64``. The declared width disambiguates compact
integers. All referenced fields must be present, non-null and compatible,
even in a disjunction. Missing or incompatible properties fail locally.
The client checks the serialized proposal that will be submitted.
An invalid proposal, including ``None``, raises an error locally.
Proposed views omit arbitrary processors because their output might
violate the value rule.

``put()`` and ``remove()`` return a boolean recording the server's decision.
Removal always requires a present entry matching the full predicate.
``put_all()`` accepts a mapping or an iterable of pairs, validates the
whole input and returns a tuple of decisions in input order. Use pairs
for distinct serialized keys that compare equal in a Python dictionary.
The view captures the input pairs and binds all keys before encoding
values. Keep the referenced objects stable until the call completes.
The view limits the number of targets and total encoded key and processor
bytes using ``max_entries`` and ``max_bytes``. It submits one guarded put
at a time under a shared deadline. Each entry is atomic. Other writers
can intervene between entries. Closing or reloading the view stops later
rows from being submitted.

Use ``put_returning`` or ``remove_returning`` to inspect the previous
mapping in the same entry operation. ``ViewWriteResult.applied`` records
the decision. ``was_member`` distinguishes a prior null mapping from an
absent or excluded row. ``previous`` contains only a prior member's value.
A valid proposal can replace an excluded row without exposing that value.

``put``, ``put_all`` and ``put_returning`` inherit the source's default
expiry when ``ttl`` is omitted. Nonzero expiry is available only for
``put`` and ``put_all`` on proposals without a key guard. Each accepted
entry then uses one timed put. Positive expiry is in whole milliseconds
up to 2,147,483,647. Use -1 for no expiry. Other write policies reject
nonzero expiry before dispatch, including inherited defaults previously
ignored. Use ``ttl=0`` explicitly for normal processor expiry. A processor
cannot guarantee that a previous timer survives. There is no second write
to set a timer.

Use ``invoke(key, processor)`` or ``invoke_all(processor)`` on a key or
current-entry view to process present matches. For all three policies,
``clear()`` removes current matches individually and returns the keys
confirmed removed. Concurrent inserts can remain. It never truncates
the cache. Both ``invoke_all()``
and ``clear()`` accept either ``keys=`` or an extra ``filter=``. Omit
both to select the whole view. An empty key selection does nothing.
Explicit keys are bounded by the view's entry and byte limits. Repeated
serialized targets fail before dispatch. The processor checks presence
and the full predicate again under the entry lock.

``invoke_all()`` returns a tuple of reported entries. An omitted row
or a null processor result alone cannot confirm a change. On a bulk
failure after admission, ``ViewWriteError.decisions`` contains the
confirmed prefix for ``put_all()``. For ``invoke_all()`` and ``clear()``,
``ViewWriteError.results`` contains the earlier rows, with boolean removal
decisions for ``clear()``. Cancellation propagates to the caller.
Deploy the `Java v0 invokeAll fix <https://github.com/oracle/coherence/issues/253>`_
for reliable reporting of processor errors on v0.

A mutation can commit before a failure, cancellation or lost reply.
There is no batch rollback. The view withdraws the affected generation
and reloads without replaying the write. Use ``await view.wait_ready()``
before reading again. A reload can include later changes by another
writer. Closing the view prevents new writes and leaves the cache open.

Use ``view.make_read_only()`` to permanently stop new writes through all
aliases of that writer. ``view.read_only`` stays true across recovery.
Admitted operations may finish. Other views and the source remain independent.
Native Extend rechecks the view and its listener generation at dispatch,
including each filtered processor continuation. Closing the view, changing
it to read-only or losing coverage while queued prevents that send.
A confirmed result describes the original entry operation. Wait for the
local view to catch up before relying on its image.

Use ``keys = await full.to_keys()`` and ``full = await keys.to_values()``
to switch between key-only and full views. Each opens a new read-only
view with the same predicate and limits. The old view closes only after
the new subscriptions are acknowledged and the new image is ready.
If opening fails, the original view remains open. Recreate local indexes
and change subscriptions on the new view.

Keys-only views
~~~~~~~~~~~~~~~

Choose ``key_view`` for membership, counts or a detached tuple of keys.
All three operations read the local image. A key view has no ``get()``.
Keys with matching null values are members. Keys that compare equal in
Python can still have distinct wire identities.

.. code-block:: python

    async with await cache.key_view(predicate, max_bytes=1024 * 1024) as keys:
        print(await keys.contains_key("a"))
        print(await keys.size())
        for key in await keys.snapshot():
            print(key)

Both listeners are lite. One tracks deletion and departure from the
predicate (0x14), the other insertion and entry (0x09). An update within
the result leaves membership unchanged. Initial loads, restricted repairs
and recovery query only keys. A shared full listener can cause the server
to send event values, which the key view ignores. Returning to lite mode
requires a new subscription and reconciliation.

Only serialized key bytes count towards the resident limit. The pending
limit covers dirty keys and staged key responses. Entry limits, readiness,
verification, independent close and gap recovery apply to all view modes.

Projected views
~~~~~~~~~~~~~~~

Use ``projected_view`` when you need a derived result for each matching key.
For example, this JSON cache holds orders with an amount and an optional
tracking code. The server selects orders by amount. Python keeps the
tracking code for each match.

.. code-block:: python

    def tracking_code(order):
        return order.get("tracking") if order is not None else None

    large = Filters.greater("amount", 100)
    async with await cache.projected_view(large, tracking_code) as tracking:
        if await tracking.contains_key("order_1"):
            print(await tracking.get("order_1"))
        for entry in await tracking.snapshot():
            print(entry.key, entry.value)

The callback receives the original value, including a stored ``None`` if
the entry matches. A result of ``None`` still occupies a key. Use
``contains_key()`` to distinguish it from absence. Each read returns a fresh
copy. Non-null results must round-trip through the session serializer with
the same Python type. Use explicit POF types such as ``pof.Int64`` for
integer results in a POF session.

The view worker calls the same function serially on initial load, repair,
verification and recovery. Use a deterministic function with no side
effects. It can be synchronous or asynchronous. Keep it short, propagate
cancellation and never wait for the same view to close or become ready.
A mapping or conversion error fails creation or causes a live view to
withdraw and rebuild. No partial batch becomes visible.

The server filters the original entries. The listeners and queries still
transfer full source values as in ``cache.view()``. Only serialized keys
and projected results count toward the resident byte limit. A null result
adds no bytes. The pending limit covers dirty keys and staged projected
rows. For server-side extraction of individual event values, see
``cache.listen_projected()``.

Extracting on the server
~~~~~~~~~~~~~~~~~~~~~~~~

Use ``cache.extracted_view(predicate, extractor)`` when the server can
extract the required field. The predicate selects the original entries.
The server sends the extracted result for each match. A null result
still has a key. Use ``contains_key()`` to check membership.

.. code-block:: python

    active = Filters.equals("active", True)
    async with await cache.extracted_view(active, "customer.name") as names:
        if await names.contains_key("order-42"):
            print(await names.get("order-42"))
        async with await names.index() as index:
            unnamed = await index.keys(None)

Pass a property, property chain or identity extractor. Method calls,
key extractors, binary POF paths and multi-extractors are unsupported
as the projection. Use ``projected_view()`` for a Python callable.
Both APIs return a read-only ``ProjectedView`` with the same local
selection, change subscription, index and recovery behavior.

Initial loads, verification and repairs use the same frozen extractor
and source predicate. The view subscribes to lite departures and
transformed arrivals and updates. A notification marks the key for
a fresh extraction, even if the proxy sends an untransformed event.
A delayed event cannot overwrite a newer result.

Some v0 proxies can omit processor results without reporting a failure.
On v0 each extraction first queries the matching keys, bounded by the
entry and byte limits. The two queries share a deadline. If their keys
disagree, including during a concurrent membership change, the view
discards the staged result. Construction fails during initial loading.
A live view withdraws the affected generation and attempts a fresh load.

Selecting local rows
~~~~~~~~~~~~~~~~~~~~

Call ``await view.select(match)`` to filter a detached snapshot of the
last committed image. Omitting ``match`` returns the whole snapshot.
Full and projected views return tuples of entries. Their predicates
receive a key and a value, including ``None`` for a present null. A key
view returns a tuple of keys and passes only the key to the predicate.
Selection does not load values or send a new query.

.. code-block:: python

    async with await cache.view(Filters.always()) as orders:
        unpaid = await orders.select(lambda key, order: order is not None and not order["paid"])

    async with await cache.key_view(Filters.always()) as names:
        european = await names.select(lambda key: key.startswith("EU-"))

Use a Python callable returning a boolean or an awaitable boolean.
The callback sees detached data and can read the view again. A repair
that commits while the callback waits leaves the selection on its original
snapshot. Closing the view or withdrawing its generation prevents a
pending selection from returning stale rows. Callback failures propagate
to the caller without changing the view.

Pass ``order_by`` to sort the selected rows. The function takes the
same arguments as the predicate and may be asynchronous. It runs once per
selected row. Return comparable Python values, choosing a position for nulls
if needed. Use ``reverse=True`` for descending order. Ties always use
ascending serialized key bytes, so distinct keys survive equal sort ranks.

.. code-block:: python

    async with await cache.view(Filters.always()) as orders:
        recent = await orders.select(
            lambda key, order: order is not None,
            order_by=lambda key, order: order["created"],
            reverse=True,
        )

Local lookups and filter expressions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Full, projected and extracted views provide two presence-aware reads.
``await view.lookup(key)`` returns a detached entry for a match, including
a null value. An absent key returns ``None``. ``await view.get_all(keys)``
reads one committed image. It omits misses and returns the first occurrence
of each serialized key in request order. Use a list when distinct keys
compare equal in Python. A set may discard one before the call.

Use ``select_local`` to reuse filters against the resident values.
For example, to find scores above 10 for a subset of JSON string keys
and put the highest scores first, use the following query.

.. code-block:: python

    score = Extractors.extract("score")
    keys = Filters.is_in(Extractors.key(), {"a", "b", "c"})
    rows = await view.select_local(
        keys.And(Filters.greater(score, 10)), order_by=score, reverse=True
    )

Use identity, key or a direct public field on a dictionary or an object
with stored attributes. Dotted property expressions such as ``child.active``
traverse up to 64 direct fields. Paths are frozen when selection starts. A
null record or parent has null fields. A missing field on a non-null record
raises an error. Properties, methods, indexed container access and POF
property indexes are unsupported. Supported predicates include constant and logical filters,
comparisons, null tests, membership and ranges. Each comparison requires
the same scalar type on both sides. Use Python signed 64-bit integers,
POF Int32 or Int64, strings, or booleans. Boolean false sorts before true;
booleans never compare as integers. Null sorts first ascending and last descending.
It fails ordered tests and membership. Strings use Java UTF-16 ordering.
Ties use ascending serialized keys in either direction. Expressions allow
64 levels and 65,536 nodes, field steps and membership operands combined.
These local read expressions do not expand proposed-entry write admission.

Unsupported expressions raise locally. For arbitrary Python logic use
``select`` with callbacks. For fresh storage results use the source methods.

.. _local-projection-indexes:

Local view indexes
~~~~~~~~~~~~~~~~~~

A full-value view can index its stored values and several properties of
the same committed image. For example, look up orders by status or by
amount without maintaining separate views.

.. code-block:: python

    async with await cache.view(Filters.always()) as orders:
        async with (
            await orders.index() as by_value,
            await orders.index_by(lambda row: row.get("status") if row is not None else None) as by_status,
            await orders.index_by(lambda row: row.get("amount") if row is not None else None) as by_amount,
        ):
            exact = await by_value.keys({"status": "pending", "amount": 150})
            pending = await by_status.keys("pending")
            large_orders = await by_amount.range_keys(lower=100)

Use a fast, deterministic, synchronous extractor. It receives a detached
value, including ``None`` for a mapped null. The result must round-trip
through the session serializer. Extraction runs during construction and
repair. A lookup never calls the extractor. Avoid blocking the view worker
or waiting for work on the same view.

For frequent equality lookups on a projected view, build an index over
the current result. For example, this JSON cache stores orders with
an optional status. The server selects large orders. The local index
groups their keys by status.

.. code-block:: python

    large = Filters.greater("amount", 100)

    def status(order):
        return order.get("status") if order is not None else None

    async with await cache.projected_view(large, status) as orders:
        async with await orders.index(max_bytes=4 * 1024 * 1024) as by_status:
            pending = await by_status.keys("pending")
            missing_status = await by_status.keys(None)

``keys(value)`` returns a tuple of detached matching keys in unspecified
order. An empty tuple means no matches. Equality compares the complete
session-encoded indexed value. For POF, ``pof.Int32(1)`` and ``pof.Int64(1)``
select separate buckets. Use a stable encoding. Even logically equivalent
mappings can encode differently if their field order differs.

For ordered lookups, index strings or numbers. For example, these
queries use a JSON cache of orders with an optional numeric amount.

.. code-block:: python

    async with await cache.projected_view(Filters.present(), lambda order: order.get("amount")) as orders:
        async with await orders.index() as amounts:
            # At least 100 and less than 200
            in_band = await amounts.range_keys(100, 200, include_upper=False)
            above = await amounts.range_keys(lower=200, include_lower=False)
            unknown = await amounts.keys(None)

``range_keys`` returns detached keys in ascending value order.
Bounds default to inclusive. Set ``include_lower`` and ``include_upper``
independently. Omit either bound or pass ``None`` to leave that end open.
Ties use ascending serialized key bytes, even across different numeric
widths. Nulls stay outside ranges. Reversed bounds return an empty tuple.

String order follows Python string comparison. Numeric order supports
integers and floats, including POF Octet, Int16, Int32, Int64, BigInteger,
Float32 and Float64. Use the session's types for bounds. Numeric widths
compare by value without converting large integers to floats. Negative
and positive zero tie, and NaN sorts before other numbers. Mixing strings
and numbers or ordering other types, including booleans, raises
``TypeError``. Equality remains available on those indexes.

The first range lookup sorts the distinct non-null encoded buckets.
Further lookups use binary search until a bucket appears or disappears.
The index retains references to existing frames and discards the ordering
when the index closes.

Projected and server-extracted views index their stored results with
``index()``. A key view already supports local membership via
``contains_key()``. Building, querying and closing an index make no server
calls. Use ``cache.add_index()`` for a server index.

Build an index while the view is ready. Its buckets change atomically with
the committed image, including when a repair was in progress during the
build. Each index has a separate ``max_bytes`` limit that defaults to the
view's limit. The final batch size counts each encoded key and indexed
value, even when several keys share a value. A full-value index counts
the stored null frame. A null property or projection counts only the key.
A property index can stage up to one additional budget of encoded changes
during repair. Python container overhead is excluded. See
``index.resident_bytes`` for the current charge.

A build that exceeds the limit raises ``ViewCapacityError``. An extractor
error also fails the build. If either occurs during a later repair, only
that index closes and subsequent lookups raise the error. Other indexes,
the view and its change subscriptions stay active. Closing the index
explicitly is idempotent.

An index belongs to one ``generation``. A stream gap, truncate or verification
reload retires it. Lookups on the retired index raise ``ConnectionError``
even after the view recovers. Call ``await view.wait_ready()``, then
call ``index()`` or ``index_by()`` again to build a replacement. Closing the view closes all
its indexes.


Intersecting local index ranges
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Pass ``java_strings=True`` to ``index`` or ``index_by`` to order string
buckets by Java UTF-16 code units. Existing indexes retain Python ordering.
Use ``between`` to describe a range with the same bounds as ``range_keys``.
All ranges must belong to the same view and live generation.
The first range determines the order of the detached results.

.. code-block:: python

    async with (
        await view.index_by(lambda row: row["amount"]) as amount,
        await view.index_by(lambda row: row["status"], java_strings=True) as status,
    ):
        rows = await view.select_indexed(
            amount.between(100, 200, include_upper=False),
            status.between("open", "open"),
        )

Following local changes
~~~~~~~~~~~~~~~~~~~~~~~

Call ``changes()`` on a full, keys-only or projected view to observe its
committed results. Each subscription starts on context entry or the first
read. Use a context manager to detach promptly if you break out of the loop.

.. code-block:: python

    from coherence import ViewChangeKind

    async with await cache.view(predicate) as view:
        async with view.changes(max_pending=12000, max_bytes=80 * 1024 * 1024) as changes:
            async for change in changes:
                if change.kind == ViewChangeKind.RESET:
                    print("Discard generation", change.generation)
                elif change.kind == ViewChangeKind.SYNCHRONIZED:
                    print("Complete generation", change.generation)
                else:
                    print(change.kind, change.key, change.old, change.new)

Choose either ``key`` or ``match`` to restrict a subscription locally.
A non-null key is serialized when creating the subscription. For example,
``view.changes(key=1)`` excludes the JSON boolean key ``True``. Omitting
both selectors follows the whole image.

.. code-block:: python

    async with await cache.view(Filters.always()) as orders:
        async with orders.changes(match=lambda k, v: v is not None and not v["paid"]) as unpaid:
            async for change in unpaid:
                print(change.kind, change.key)

A change predicate takes the key and value, or just the key for a key
view. Supply a fast, deterministic synchronous function returning a bool.
It runs on detached data during replay and after each committed repair.
Changing from excluded to included produces an insert. The opposite
transition produces a delete. Changes outside the selection use no queue
space. Only included sides count towards the byte budget. A callback
failure discards the affected subscription's queue and raises on its next
read. Other subscriptions and the view remain available.

The selected image arrives as one ``INSERT`` per member, in unspecified
order, then ``SYNCHRONIZED`` even for an empty image. A subscription started
during recovery waits for the new image. Subsequent changes reflect the
results of completed repairs. Entering the predicate is an insert, leaving
is a ``DELETE``. Full and projected views emit ``UPDATE`` only when the
stored value bytes change. Multiple source writes can coalesce. Use a map
listener when you need individual backing events.

An insert carries the new value, a delete the old value, and an update
both. Use the kind to tell an absent side from a present ``None``. A key
view omits both values. A projected view supplies just the projections.
Each consumer receives detached data. No new server requests are needed.

A gap, truncate or verification reload drops unread changes from the
retired generation and emits ``RESET`` with that generation number. Discard
the previous image. Wait for replacement inserts and ``SYNCHRONIZED`` before
using the next image. A view failure propagates to readers. Closing the
view ends iteration.

The queue limit defaults to ``max_entries + 2`` notices including markers.
The byte budget defaults to the view's ``max_bytes`` and counts serialized
keys and both value frames. Allow room for the full image and any changes
during replay. Overflow discards the queue, detaches just that consumer and
raises ``ViewCapacityError`` on its next read. A new subscription begins with
a fresh replay. Closing a subscription or cancelling its pending read also
detaches only that consumer. Use one reader per subscription.

Staging a change predicate
~~~~~~~~~~~~~~~~~~~~~~~~~~

By default a synchronous ``changes(match=...)`` predicate runs during
publication and only selected changes count against the delivery queue.
To defer evaluation until after publication, supply both
``staging_pending`` and ``staging_bytes``. These positive limits cover
the unfiltered input, including replay and its synchronization marker.
``max_pending`` and ``max_bytes`` still apply separately to selected
changes. Allow room for the initial image and markers. A gap drops both
queues. Exceeding either budget ends only that subscription with
``ViewCapacityError``. Keep predicates short because they run on the
event loop in both modes.

Recovery and periodic reconciliation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

After a detected stream gap, truncate or failed live repair, the view
immediately enters ``ViewStatus.RECOVERING``. Local reads raise
``ConnectionError``. The cache restores lost subscriptions and waits for
acknowledgements before the view runs a fresh query. Changes during the
reload are reconciled before reads resume. Ordinary updates, clear and expiry
use the same filtered rechecks as initialization. Duplicate or delayed events
cannot supply a stale value directly.

``await view.wait_ready()`` waits for a complete image. An acknowledged write
can still precede its event. Cancelling a waiter leaves the view running.
Each recovery has at most five attempts with exponential backoff within a
single deadline (``recovery_timeout_seconds``, default 30). Exhausting that
budget or exceeding resident capacity puts the view in ``ViewStatus.FAILED``.
Reads and waiters then raise the failure. Close the failed view before opening
a fresh one.

The server has no replay position. A silently missed event can leave a view
stale, including after an acknowledged reconnect (see
`Coherence issue 231 <https://github.com/oracle/coherence/issues/231>`_).
Periodic reconciliation is off by default. Set ``verify_interval_seconds``
to request a full reload after each interval measured from the last successful
load. It temporarily suspends reads and adds server work even on a quiet cache.
Neither retry delays nor periodic reloads guarantee event delivery.

.. code-block:: python

    async with await cache.view(predicate, verify_interval_seconds=60) as view:
        await view.wait_ready()
        stats = view.metrics
        print(stats.resident_entries, stats.resync_count, stats.last_error)

Destroying or releasing the source cache or closing its session closes the
view. A new cache with the same name needs a new view. Exiting the context or
calling ``await view.close()`` repeatedly is safe and leaves other views and
the source cache open.

Capacity and metrics
~~~~~~~~~~~~~~~~~~~~

A view keeps all matching entries. The defaults are 10,000 entries and
64 MiB (``max_bytes``) per published or replacement image. Exceeding either
limit raises ``BufferError`` without evicting matches. Pending repairs are
limited to 1,000 distinct keys and 8 MiB (``max_pending_bytes``). Overflow
or more than 64 consecutive repair rounds triggers recovery on a live view.
During initial load, exceeding a limit fails creation.

``view.ready`` reports current availability. ``view.metrics`` returns an
immutable snapshot with these fields.

* ``status`` and ``generation`` identify the current state and generation.
  Generation starts at one and advances when an image is retired.
* ``resident_entries`` and ``resident_bytes`` describe the published image.
  Both are zero while unavailable.
* ``pending_keys`` counts queued and in-flight keys once each, even on repeated
  writes. ``queue_high_water`` is the lifetime peak of this count.
* ``pending_bytes`` counts queued and in-flight key identities and staged
  repair rows. Byte budgets use serialized key identities and wire value sizes.
  Python object overhead, transport buffers and caller copies are excluded.
* ``resync_count`` counts successful full replacements, including periodic
  reloads. Initial load, ordinary repairs and failed attempts do not increment it.
* ``last_error`` retains the latest recovery error or terminal failure message
  after a successful rebuild. Initially it is ``None``.

Restricted reply identities
---------------------------

Queries using :meth:`~coherence.filter.Filters.for_keys` validate returned key
identities before decoding values. This includes final JSON controls produced
by serialization handlers. Restricted value queries use entry replies so that
each value has a verifiable key. Empty restrictions validate locally and send
no query.

JSON and POF bulk reads and processor streams reject foreign or repeated reply
keys. Valid omitted rows remain valid, including processors that return no row.
A streamed prefix may already have been delivered when a later row fails.
The operation ends with an error and is never replayed. These checks cannot
recover key distinctions already erased by server-side serializer conversion.

Reconcile selected source rows
------------------------------

Use :meth:`~coherence.client.NamedMap.reconcile` to read selected keys without
opening a continuous view. For example::

    rows = await cache.reconcile(
        ["second", "missing", "first", "second"],
        max_entries=500, max_bytes=1024 * 1024,
    )

Rows follow first-request key order after serialized duplicate keys coalesce.
A returned row whose value is None is a mapped null. Absent, expired or
predicate-excluded keys produce no row. The optional predicate uses the same
supported subset as a continuous view and defaults to Always.

Both limits must be positive integers. Selected keys and staged results each
have the supplied capacity. Result bytes include original key and value
frames; allow additional memory for decoded objects and transport buffers.
The operation bypasses near caches, uses at most 256 keys per restricted
query, and shares one deadline across all batches. An unrepresentable key
requires one predicate scan that retains only selected matches. A failure
discards every staged row. Concurrent changes may be observed between batches.

Order a complete query locally
------------------------------

Use :meth:`~coherence.client.NamedMap.entries_by` for a key, whole scalar value
or direct public field. For example::

    rows = await cache.entries_by(
        Extractors.identity(), Filters.present(),
        reverse=True, max_entries=500, max_bytes=1024 * 1024,
    )

Supported values are signed integers and strings of one consistent type.
Strings follow Java UTF-16 ordering. Nulls sort first ascending and last
descending. Ties always use ascending serialized key bytes.

Use :meth:`~coherence.client.NamedMap.entries_ordered` with an optional
synchronous entry comparison for other orders. It returns a negative integer,
zero, or a positive integer. The callback chooses null placement. With no
comparison, rows use serialized key order. Callbacks receive separate decoded
arguments after the query completes and run without a cache or view lock.
Cancellation cannot interrupt a callback that is already executing.

Both APIs require positive row and byte capacities. Each accepted row costs
its original key and value frames. Allow additional memory for decoded objects,
callback arguments, sorting and transport. Capacity, decoding, callback or
terminal errors discard the entire result. One deadline covers query and sort.

The server evaluates the predicate in one query. These APIs do not establish
a distributed snapshot or add paging anchors. Use ordinary entries with a
server comparator for incremental server-side value ordering.
