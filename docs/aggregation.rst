..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Aggregation
===========

Sometimes you don't need the actual data objects that are stored within the
data grid, but the derived, calculated result based on them. This is where
Coherence aggregation features come in handy.

Aggregations can be executed against the whole data set, or they can be
limited to a subset of the data using a query or a key set.  See the utility
class `Aggregators <api_reference.html#aggregators>`_ for the aggregators
supported out-of-the-box by this client.

An explicit ``keys=set()`` selects no entries. Omit both keys and filter
to aggregate the entire cache. Do not supply both. The server computes
the empty result using the selected aggregator, so a count returns zero
and a minimum returns ``None``. On v0 the client sends a never-matching
filter for an empty set. On v1 it sends the explicit empty keys selector.
Restrictions on aggregators that do not support key sets still apply.

The following example demonstrates various aggregation operations against
a `NamedMap`:

.. literalinclude:: ../examples/aggregators.py
    :language: python
    :emphasize-lines: 47, 50, 53, 56, 60
    :linenos:

* Line 47 - Returns a list of distinct hobbies across all entries
* Line 50 - Returns a count of all Hobbits
* Line 53 - Returns a count of all Hobbits over age 40
* Line 56 - Returns an average of all Hobbits under the age of 40
* Line 60 - For each hobby, list the oldest Hobbit for that interest

Reducer keys and nullable groups
--------------------------------

A reducer returns a dictionary of cache keys and projected values. A
grouping returns a dictionary of labels and child results. A null group
label or a null projection is represented by ``None``, including when
Java omits a nullable JSON field. A reducer row must have a key.

The client checks the returned reducer key against its original encoding
and any explicit selection before returning the dictionary. These checks
also apply inside priority, composite and grouped aggregations. An invalid
key or a collision fails the result. For example, JSON keys ``true`` and
``1`` are distinct on the wire but compare equal in Python. In this case
use an entry stream and keep the rows separate. A Python set or dictionary
can also merge equal keys before the call.

Keep the same key schema across all participants. A server can materialize
a key while building a result map, changing a boxed POF field to a compact
integer or combining equal objects with a different JSON field order. A
client cannot recover the original keys from that response alone. Some
servers cannot serialize an empty reducer map in JSON. The client reports
the server error. POF supports empty reducer maps.

Continuous aggregation
----------------------

Use a continuous aggregation when several clients need to read a result
that the storage members maintain as entries change. Creating a definition
freezes the aggregator and optional filter locally. The first call to
``register()`` installs it on the service.

.. code-block:: python

    from coherence import Aggregators, Filters

    open_orders = cache.continuous_aggregation(
        Aggregators.count(), filter=Filters.equals("status", "open")
    )
    await open_orders.register()
    try:
        print(await open_orders.query())
    finally:
        # Only the owner of the shared definition should remove it.
        await open_orders.remove()

Another client can construct the same definition on the same cache and
call ``query()`` directly. Closing a session or releasing a cache leaves
the registration in place. Removal affects all clients. Use a new handle
to access the definition after releasing the original cache.

Supported aggregators are ``count``, ``min``, ``max``, ``sum``, ``average`` and
``distinct``. The filter follows the continuous query view predicate rules
and defaults to all entries. Results use the ordinary aggregation codec,
including null results for an empty selection where applicable.

This feature needs a gRPC v1 session and CacheService protocol 2. Each
operation negotiates a separate stream with one request deadline. A v0
session or a proxy that negotiates only protocol 1 raises
``OperationNotSupportedError``. All storage members must also support the
operation. The service can reject registration in a mixed cluster even
after successful negotiation. Ordinary cache operations remain available.

A timeout or cancellation can occur after the service applied a change.
The client never retries automatically. Check the shared definition before
deciding whether to repeat a registration or removal.
