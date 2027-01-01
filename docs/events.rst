..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Events
======

Coherence provides the ability to subscribe to notifications pertaining to
a particular map/cache. In addition to listening for specific
events, it is possible to listen to events for changes made to a specific
key, or using a Filter, it's possible to limit the events raised to be
for a subset of the map entries.

The following example demonstrates using lifecycle and map events.

.. literalinclude:: ../examples/events.py
    :language: python
    :emphasize-lines: 25-39, 45-46, 50-54, 60-66, 71-77
    :linenos:

* Lines 25-39 - Using `NamedMap.on() <api_reference.html#coherence.NamedMap.on>`_,
  define listeners supported events and pass in a lambda to print the invocation.
  Then one by one, trigger each of the events and ensure enough time is given
  for the event to occur.
* Lines 45-46 - Create a new `MapListener <api_reference/event.html#maplistener>`_
  and for any event, print the result.
* Lines 50-54 - Add the `MapListener` that will be triggered on all events
  For this section, events will be printed for inserted, updated, and deleted.
* Lines 60-66 - Add the `MapListener` that will be triggered when any entry
  is inserted.  For this section, only the inserted event will be printed.
* 71-77 - Add the `MapListener` that will be triggered when an entry's value's
  length is greater than 1 and only for updated and removed events.  For this
  section, only updated and deleted events will be printed once the loop progresses
  enough to insert values larger than "9"

Selecting changes and event origins
------------------------------------

Use ``Filters.value_change("length()")`` to receive updates when a string
changes length. Changing ``"aa"`` to ``"bb"`` produces no callback for this
listener. Changing ``"bb"`` to ``"ccc"`` delivers both original values.
The extractor can also select a property or a chain on a materialized value.

.. code-block:: python

   from coherence import EventOrigin, Filters
   from coherence.event import MapListener
   from coherence.filter import MapEventFilter

   listener = MapListener().on_any(lambda e: print(e.key, e.old, e.new))
   changes = Filters.value_change("length()")
   deletes = Filters.cache_event(MapEventFilter.DELETED, origin=EventOrigin.NATURAL)
   await cache.add_map_listener(listener, changes)
   await cache.add_map_listener(listener, deletes)
   # Keep the selectors unchanged for removal.
   await cache.remove_map_listener(listener, changes)
   await cache.remove_map_listener(listener, deletes)

``Filters.cache_event`` accepts an optional value predicate and defaults to
``EventOrigin.BOTH``. A synthetic delete can indicate eviction or expiry.
Use the event metadata below to distinguish these where supported.
Final JSON origin masks must contain the integer value for natural,
synthetic, or both events (1, 2, or 3). Invalid masks are rejected before
listener registration, including masks supplied by application encoders.
These selection bits are separate from incoming event-ID flags.

With a POF session, register ``Filters.semi_lite(MapEventFilter.UPDATED)``
as a full listener (the default). The server sends the new value and
omits the old value. Key listeners sharing this cache still receive their
ordinary events. JSON sessions reject this transformer locally. Use all
three selectors only as the outer filter of a listener.

Projected events
----------------

Use ``await cache.listen_projected(extractor, callback, predicate=...)`` to
receive part of each changed value. The server evaluates the optional
predicate on the original entries, then applies the same extractor to
the old and new values. An update matches if either value passes the
predicate. Omitting the predicate selects all inserts, updates and deletes.

This example uses a fresh string key and a JSON cache. Updating the value
from ``"hello"`` to ``"world!!"`` selects the event and returns lengths 5 and 7.

.. code-block:: python

    import asyncio
    from coherence import Extractors, Filters

    async def watch_lengths(cache):
        changes = asyncio.Queue()
        selected = Filters.equals(Extractors.identity(), "world!!")
        async with await cache.listen_projected(
            Extractors.extract("length()"), changes.put_nowait, predicate=selected
        ):
            await cache.put("greeting", "hello")
            await cache.put("greeting", "world!!")
            event = await asyncio.wait_for(changes.get(), timeout=5)
            print(event.key, event.old, event.new)  # greeting 5 7

The callback can be synchronous or asynchronous. Each ``ProjectedEvent``
carries the cache name, event type, original key and the metadata described
below. An absent or null result is ``None``. POF preserves result types, so a
Java Integer length arrives as ``pof.Int32``. Ordinary listeners on the same
cache continue to receive the original events.

Use the same predicates as for continuous views. The projection operates on
materialized values and supports identity, properties, no-argument methods
permitted by the server and chains of these. Key extractors, binary POF paths,
multi-extractors and method arguments are excluded from the projection.

Registration returns a ``ProjectionSubscription`` after acknowledgement.
Events can arrive before registration returns. Equal encoded subscriptions
share one full listener. Each callback has an independent ``close()`` and
``closed`` flag. Closing the last subscription waits for server removal.
A rejected close can be retried. Already queued callbacks may still run.
Stream recovery uses the selector bytes captured at registration.

Event metadata
--------------

Key and filter listeners can read three properties on each ``MapEvent``,
including lite events. Reading these flags does not deserialize the key
or either value.

* ``expired`` is ``True`` when the v1 server reports expiry and ``False`` when
  it does not. Protocol v0 has no expiry field, so the property is ``None``.
* ``synthetic`` reports whether the server marked the event as synthetic.
* ``priming`` identifies an initial notification marked by the server, such
  as the current entry delivered to a ``MapListener(priming=True)`` on a key.

For a deletion callback, test ``event.expired is True`` to count confirmed
expirations. Use ``event.expired is None`` to handle an unknown cause on v0.
A synthetic event or an absent old value alone cannot establish expiry.

Delivery and recovery
---------------------

Map callbacks run in order on one asyncio worker per cache. An async callback
can await a cache operation, including removing its own registration. Keep
callbacks nonblocking so the event loop can service other requests. A callback
exception is logged and other listeners continue. On servers that support it,
``MapListener(synchronous=True)`` requests synchronous server delivery. A write
can complete before the Python callback finishes.

If the event stream ends or the session reconnects, the client restores
acknowledged subscriptions on a fresh stream. It discards pending callbacks
from the old stream and clears near-cache entries before allowing reads.
The worker can queue up to 1,024 events. If that queue fills, the client logs
the overflow and restarts the stream. Events missed during a gap cannot be
replayed. Recheck the backing cache before relying on state derived from events.

Checking a filtered result after a gap
--------------------------------------

A view subscribes first to lite removal events (mask ``0x14``, deleted
or left the predicate) and then to full upserts (``0x29``, inserted,
entered or stayed in the result). A public listener can share this stream.
Closing one view leaves the other views and the public listener active.
A shared full subscription can supply values to a lite listener. Keep
removal logic independent of those values.

A callback can run before a view finishes rechecking the key. After a
detected gap, use ``await view.wait_ready()`` to wait for a fresh image.
To check convergence, pause writes, allow pending repairs to finish and
compare the snapshot with a filtered server query from another session.
An empty event poll or a subscription acknowledgement alone cannot prove
that no update was lost.

Some older v0 servers can acknowledge a restored subscription and miss
removals during rapid reconnects. Check the
`server fix for issue 231 <https://github.com/oracle/coherence/issues/231#issuecomment-8111055870>`_
against the actual build you deploy. Optional periodic reconciliation
can refresh a view after a silent gap. It cannot recover individual
callbacks. See :doc:`querying` for the cost and availability trade-offs.

Each incoming notification is delivered once to each listener object, even when
key and filter registrations overlap. Removing one registration preserves the
others. Distinct notifications remain distinct. Each callback receives fresh
decoded event data, so changing a key or value in one callback does not change
another callback's event. Internal near-cache and view invalidations run before
user callbacks. This does not provide durable replay across a disconnection.

A key listener with priming=True receives the current mapping after its
subscription is acknowledged, including when another listener already owns that
key. A rejected subscription discards its queued priming callbacks. Restoration
uses the flags of the remaining owners. Synthetic and priming flags remain
independent.

A priming listener can also use Filters.for_keys(Filters.always(), keys).
The key set is limited to 1,024 distinct serialized keys and 16 MiB of key frames.
Each key registration is acknowledged under one deadline. This is not an atomic
snapshot. A failure can leave earlier keys registered. Removing the same
listener and selector detaches those registrations and is retryable. Keep the
selector object for removal. Its serialized keys are frozen at registration.
Direct and overlapping key-set registrations have independent lifetimes.

Listener owners are tracked by object identity, including unhashable subclasses.
Event masks must be integer combinations of the six supported bits, with at
least one bit set. Booleans, negative values and unsupported bits are rejected
before registration.

Priming registrations carry full values even when requested as lite. The full
route remains while a priming owner is active. Repeat priming requests target
the new owner without installing a second full subscription.

Event selectors describe notifications and cannot be used as entry query
predicates or conditional processor guards. This applies after JSON encoding,
including controls returned by custom handlers and selectors nested in
extractors, comparators or indexes. Valid listener projections keep their event
selector and use an entry predicate inside it.

Known control children and embedded write target identities are checked before
dispatch. Ordinary nullable values, optional comparators and application data
remain valid. Duplicate embedded targets are rejected using serialized key
identity, including equivalent string escapes.
