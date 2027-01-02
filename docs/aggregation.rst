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
single-extractor grouping returns a dictionary of labels and child results. A null group
label or a null projection is represented by ``None``, including when
Java omits a nullable JSON field. A reducer row must have a key.

The client checks the returned reducer key against its original encoding
and any explicit selection before returning the dictionary. These checks
also apply inside priority, composite and grouped aggregations. An invalid
key or a collision fails the result. For example, JSON keys ``true`` and
``1`` are distinct on the wire but compare equal in Python. In this case
use an entry stream and keep the rows separate. A Python set or dictionary
can also merge equal keys before the call.

Known composite and reducer contracts come from the final serialized
request, including controls emitted by application JSON handlers. The
client validates the complete known result structure and encoded reducer
keys before invoking application result readers. A cache key can appear
only once across all groups of one reducer. Separate composite children
have independent key scopes, even when built from the same reducer object.
Unknown application aggregator results retain their custom decoding.

Keep the same key schema across all participants. A server can materialize
a key while building a result map, changing a boxed POF field to a compact
integer or combining equal objects with a different JSON field order. A
client cannot recover the original keys from that response alone. Some
servers cannot serialize an empty reducer map in JSON. The client reports
the server error. POF supports empty reducer maps.

Comparing, ranking and grouping by several fields
--------------------------------------------------------------

Use ``Extractors.compare`` to compare two extractions from the same
materialized value. With two numeric properties and no comparator, Java
subtracts the right operand from the left using Java numeric promotion.
With other operands or an explicit value comparator, test the sign of
the returned integer. In POF, match the Java width of the comparison
result when supplying a filter operand.

.. code-block:: python

    from coherence import Aggregators, Extractors, Filters
    from coherence.comparator import ExtractorComparator

    # JSON accounts with integer balances and limits
    over = Filters.greater(Extractors.compare("balance", "limit"), 0)
    names = Aggregators.top_values_by("owner", ExtractorComparator("length()"), 3)
    longest = await accounts.aggregate(names, filter=over)
    groups = Aggregators.group_by_multi(Aggregators.count(), "owner", "currency")
    for (owner, currency), count in await accounts.aggregate(groups):
        print(owner, currency, count)

``top_values_by`` returns up to the requested positive signed 32-bit
count of extracted values, greatest first under the comparator. It keeps
duplicates. Ties have no guaranteed order. The comparator sees each
extracted value. Java entry comparators need an entire entry and cannot
be used in this slot.

``group_by_multi`` takes an aggregator and at least two extractors.
The result is a list of ``(tuple_label, result)`` pairs in unspecified
row order. Each label follows extractor order, including ``None``
components. Keeping rows separate preserves labels such as ``(True, "x")``
and ``(1, "x")`` that Python would merge as dictionary keys. POF
retains integer widths. A multi-extractor passed to ``group_by`` also
uses the row format. Single-extractor grouping keeps its dictionary.

JSON clients reading compound groups from POF storage encountered server
serialization errors on CE 14.1.2-0-10, 15.1.1-0-6, 26.1.0-0-0 and the
tested 26.10 build. The client propagates these errors and the session
remains usable. The same queries succeeded on 27.01 snapshot build 86.

Ordering the minimum and maximum
---------------------------------

``Aggregators.min`` and ``Aggregators.max`` return the selected
non-null extracted value, or ``None`` if no value qualifies. Omit the
comparator to use natural order. In either JSON or POF, an optional
server comparator orders the extracted values.

For example, choose the longest name, breaking ties by selecting the
lexicographically smallest one. For names ``a``, ``bb`` and ``cc``, the
result is ``bb``.

.. code-block:: python

    from coherence import Aggregators
    from coherence.comparator import ChainedComparator, ExtractorComparator, InverseComparator

    by_length = ChainedComparator([ExtractorComparator("length()"), InverseComparator()])
    longest = await cache.aggregate(Aggregators.max("name", comparator=by_length))

The comparison runs on each extracted name. Its extractor can use
identity, properties, no-argument methods or chains. It cannot access a
cache key or a binary POF path. You can also use ``SafeComparator`` to
wrap a comparison. A null extraction is skipped before comparison.

Decimal minimum and maximum
---------------------------

Use ``Aggregators.decimal_min`` and ``Aggregators.decimal_max`` to compare
numbers as Java ``BigDecimal`` values. Both take a property name or
extractor and require a POF session. To compare extracted values using
their natural order or a comparator, use ``min`` and ``max`` instead.

.. code-block:: python

    from decimal import Decimal
    from coherence import Aggregators, Extractors, pof

    prices = await pof_session.get_cache("prices")
    await prices.put("a", pof.BigDecimal.from_decimal(Decimal("9007199254740993.00")))
    await prices.put("b", pof.BigDecimal.from_decimal(Decimal("0.01")))
    value = Extractors.identity()
    bounds = Aggregators.decimal_min(value).and_then(Aggregators.decimal_max(value))
    low, high = await prices.aggregate(bounds, keys={"a", "b"})
    # low is Decimal("0.01") and high is Decimal("9007199254740993.00")

Java skips nulls and returns a null result when no numbers qualify.
Python returns ``decimal.Decimal`` or ``None``, including within priority,
composite and grouped results. The decoder preserves the coefficient
and scale sent by Java regardless of the Python decimal context. For a
tie between ``1.20`` and ``1.2``, either scale can win. Reading a stored
decimal directly still returns ``pof.BigDecimal``.

Java converts ``BigInteger`` inputs exactly. For other non-decimal numbers
it calls ``doubleValue()`` before constructing a ``BigDecimal``. For example,
given only ``pof.Int64(2**60 + 1)``, ``max`` preserves that Long while
``decimal_max`` returns ``Decimal("1152921504606846976")``. Use
``pof.BigDecimal`` when every digit matters. The existing ``sum`` and
``average`` use the same conversion. Java also rounds the average, for
example to ``0.33333333`` for one third on the tested releases.

The stock JSON serializer supports decimal sum and average but lacks
aliases for decimal minimum and maximum. The latter two fail locally on
JSON sessions and are unavailable for continuous aggregation.

Choosing numeric arithmetic
---------------------------

Choose the arithmetic that matches the data. For
example, suppose a cache holds two Java Long values, ``2**60 + 1`` and
``2**60``. Java converts these values through double precision for
``sum``, losing the low bit. An explicit Long sum keeps it.

.. code-block:: python

    from coherence import Aggregators, Extractors, pof

    value = Extractors.identity()
    total = await cache.aggregate(Aggregators.long_sum(value))
    assert total == pof.Int64(2**61 + 1)

* ``long_sum``, ``long_min`` and ``long_max`` use Java's
  ``Number.longValue()`` conversion and return exact Python ``int`` in JSON
  or ``pof.Int64`` in POF. Fractional
  values truncate toward zero. The sum wraps on signed 64-bit overflow.
* ``double_sum``, ``double_average``, ``double_min`` and ``double_max``
  use double precision and return Python ``float`` in JSON or
  ``pof.Float64`` in POF. For POF use ``.value`` to obtain the Python number.
* All seven skip null extractions and return ``None`` if no numbers remain.
  They accept a property name or extractor and can be combined with
  ``priority``, ``group_by`` and ``and_then``. JSON requires the published
  aliases from `Java #264 <https://github.com/oracle/coherence/issues/264>`_
  on the deployment. Older servers can reject these requests. Python does
  not infer support from version labels, substitute decimal arithmetic,
  or retry. Continuous aggregation admits only POF ``long_sum`` from this
  explicit numeric family, under the separate requirements below.
  The existing ``sum`` and ``average`` requests keep their decimal arithmetic.

Check older deployments before using ``double_max``. On affected servers
even the maximum of two negative numbers or zeros can be Java's smallest
positive double. Use a server with the
`Java DoubleMax fix <https://github.com/oracle/coherence/issues/256>`_.
Python returns the server result unchanged. Historical ``double_min``
can return the largest finite double for an input containing only positive
infinity; enabling JSON does not change that server arithmetic. JSON quoted
``NaN`` and infinities are interpreted as numbers only for explicit double
aggregate results. Ordinary cache strings retain their meaning. On protocol
1 an empty scalar numeric result is null only after a matching successful
completion; protocol 0 still requires a result frame.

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

On gRPC, supported aggregators are ``count``, ``min``, ``max``, ``sum``,
``average`` and ``distinct``, plus ``long_sum`` on POF sessions. Continuous
minima and maxima use natural order only. Native Extend supports POF
``count`` and ``long_sum``. This does not enable the explicit numeric JSON
aggregators for continuous use or change default decimal arithmetic.
The filter follows the continuous query view predicate rules
and defaults to all entries. An empty count is zero; a long sum with no
numeric inputs is ``None``. Native counts return ``pof.Int32`` and POF long
sums return exact ``pof.Int64``, including Java's signed 64-bit overflow.
Their raw result widths are checked before any application POF reader runs.
The other gRPC operations retain their ordinary aggregation codecs.

The gRPC path needs a v1 session and CacheService protocol 2. Each
operation negotiates a separate stream with one request deadline. A v0
session or a proxy that negotiates only protocol 1 raises
``OperationNotSupportedError``. All storage members must also support the
operation. The service can reject registration in a mixed cluster even
after successful negotiation. Ordinary cache operations remain available.

Native Extend requires NamedCache 13 on the current connection. Each
operation checks the negotiated binding again, including after recovery.
Older connections reject locally before dispatch. A ready v13 proxy is
not evidence that its storage owners support maintained aggregation; the
service still checks eligibility. ``session.capabilities`` reports adapter
and negotiated protocol support, not current owner eligibility.

Equivalent serialized definitions share one registration across compatible
Java, gRPC and Extend clients on the same cache and service. A handle does
not own that registration. Recovery never reinstalls it, and releasing a
handle never sends an implicit removal.

A timeout or cancellation can occur after the service applied a change.
The client never retries automatically. Check the shared definition before
deciding whether to repeat a registration or removal. Native dispatched
registration or removal failures retain Python's conservative
``WriteOutcomeUnknown`` behavior, including an attached remote rejection
cause. Cancellation retains ``CancelledError`` with that uncertainty as
its cause. Neither an exception nor local cancellation promises rollback.
