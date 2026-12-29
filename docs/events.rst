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
