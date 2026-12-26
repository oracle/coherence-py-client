..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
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

Read-only local views
---------------------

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

The predicate is copied when the view opens. Use deterministic value filters
such as comparisons, combinations of comparisons or ``Filters.always()``.
Event, key-set and paging filters are unsupported. With POF, use the same
typed operands as in a backing query.

Opening waits for the removal and upsert subscriptions, a full server query
and any rechecks needed for keys that changed during loading. The request
timeout covers this entire sequence. No partial result is returned on failure.
``max_entries`` bounds the number of matching rows. ``max_dirty_keys`` bounds
distinct keys awaiting recheck, including those in a query. Restricted queries
use batches of up to 256 keys. If a key cannot be used in a restriction,
the view scans the original filtered result once for the batch. Exceeding either
limit raises ``BufferError`` without evicting matches.

After opening, reads are local and eventually consistent. They use the last
complete result while the server rechecks changed keys. Use a fresh server
query when you need the current backing result. ``contains_key`` distinguishes
an absent entry from a stored ``None``. Values and snapshots are copied.
A snapshot is a tuple of ``MapEntry`` objects so keys such as ``True`` and
``1`` can remain distinct.

Check ``view.status`` for availability. On a stream gap, truncate, failed query
or capacity error, the view becomes ``ViewStatus.FAILED``. Local reads and
``await view.wait_ready()`` raise the cause. Close the view and create a fresh
one to rebuild. Exiting the context or calling ``await view.close()`` releases
only this view's subscriptions. Other views and the source cache stay open.
