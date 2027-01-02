..
   Copyright (c) 2026, 2027, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Queue, deque and topic interoperability
=======================================

Queues and deques
-----------------

A gRPC v1 session can open a FIFO or paged queue. Both support the same
non-blocking operations. Choose a distinct name for each queue kind.
For a Java simple queue or deque on a dedicated POF cache, see
:ref:`extend-queues`.

.. code-block:: python

    from coherence import Session

    async def process_items(session: Session) -> None:
        jobs = await session.get_queue("jobs")
        try:
            if await jobs.offer("build"):
                item = await jobs.poll()
                if item is not None:
                    print(item)
        finally:
            await jobs.release()

Use ``await session.get_paged_queue("batch-jobs")`` for a paged queue.
``offer`` returns a boolean indicating acceptance. ``peek`` reads the head
without removing it. ``poll`` removes it. Both return ``None`` for an empty
queue, so ``None`` cannot be offered. False, zero and empty strings are
ordinary values. A concurrent consumer can remove an element between calls.

Use a deque when consumers need access to both ends.

.. code-block:: python

    jobs = await session.get_deque("priority-jobs")
    try:
        await jobs.offer_tail("normal")
        await jobs.offer_head("urgent")
        first = await jobs.poll_head()  # "urgent"
        last = await jobs.peek_tail()   # "normal" remains in the deque
    finally:
        await jobs.release()

The deque also supports ``peek_head()`` and ``poll_tail()``. Its FIFO
methods ``offer``, ``peek`` and ``poll`` append at the tail and read or remove
at the head. Each operation is independent, so use a single poll to claim
an item when consumers race.

Insertion positions and expiry
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``append(value)`` on any queue or ``prepend(value)`` on a deque to get
the signed 64-bit insertion index. Check for ``None`` to detect rejection.
Zero and negative indexes can be valid. The existing ``offer``,
``offer_head`` and ``offer_tail`` methods still return booleans.

.. code-block:: python

    if await jobs.is_ready():
        index = await jobs.append("build", ttl=30_000)
        if index is not None:
            print("Inserted at", index)

Each insertion method accepts a keyword-only ``ttl`` in whole milliseconds.
Zero uses the default queue policy and the original offer request. A positive
value expires this item, and -1 requests no expiry. Both nonzero forms
require the extended offer operation. On a QueueService reporting
``14.1.2.0.10`` they raise ``coherence.client.OperationNotSupportedError``
locally. Other proxy errors propagate. The client never retries an expiring
offer as a default offer. Readiness is a snapshot and cannot reserve space.

Queue lifecycle
~~~~~~~~~~~~~~~

.. code-block:: python

    from coherence import QueueLifecycleEvent

    def destroyed(name: str) -> None:
        print(name, "was destroyed")

    jobs.on(QueueLifecycleEvent.DESTROYED, destroyed)
    # To stop listening later
    jobs.off(QueueLifecycleEvent.DESTROYED, destroyed)

Listeners run on the event loop and receive the name. Use a short synchronous
callback. Removing it leaves already scheduled calls intact. ``TRUNCATED``
reports a proxy notification and leaves the queue usable. A call to
``clear()`` does not generate a local truncation event. The handle emits one
terminal notification, either ``DESTROYED`` for confirmed destruction or
``RELEASED`` for local retirement, including stream loss. Register listeners
again on a replacement handle.

A session shares one active handle per name. ``release()`` retires that
handle locally for all its users. ``clear()`` removes the contents and
``destroy()`` removes the queue for all clients. After destruction or a lost
stream, acquire a fresh handle by name. A timeout or cancellation while
offering or polling can leave the remote outcome unknown. Check application
state before retrying. The client never replays these operations.

.. _extend-queues:

Native Extend queues
--------------------

A simple Java FIFO or deque uses an indexed cache on a dedicated Extend connection.
The client invokes the stock queue processors on the partition associated
with the boxed Integer hash of the UTF-8 cache name. The stored QueueKey
also carries the signed Long position. Java assigns that position atomically.
There is no separate Extend QueueService negotiation.

**Deployment contract.** Dedicate one distributed POF cache to each name.
Provision it in Java with ``SimpleNamedMapQueue`` or ``SimpleNamedMapDeque``
using the same name for the cache and queue. Ensure all writers agree on
the kind, element types and POF registrations. Verify the layout and
processor support on every eligible proxy and storage member. The index
cannot distinguish a FIFO from a deque or certify expiry support.

Each acquisition of a new handle checks the index with the stock
``MaybePagedQueueProcessor`` and requires a successful peek. Only an explicit
false selects the simple layout. A paged index or missing index fails
acquisition. Ensuring the name can create an empty cache. Python never
installs an index or converts a cache. Paged queues have separate bucket
and version state and require a separate interoperability contract.
Use gRPC for paged queues and queue readiness.

For example, reserve the exact cache names when creating a session.
This example uses a local proxy. For a remote proxy, use verified TLS
as described in :doc:`sessions`.

.. code-block:: python

    from coherence import ExtendOptions, Options, Session, Transport, VerifiedExtendQueue

    options = Options(
        transport=Transport.EXTEND,
        ser_format="pof",
        extend=ExtendOptions(
            port=9099,
            plaintext=True,
            verified_queues=(
                VerifiedExtendQueue(name="orders"),
                VerifiedExtendQueue(name="priority", deque=True, expiry=True),
            ),
        ),
    )
    session = await Session.create(options)
    try:
        orders = await session.get_queue("orders")
        if not await orders.offer("shipment"):
            print("Order rejected")
        urgent = await session.get_deque("priority")
        index = await urgent.prepend("review", ttl=30_000)
        if index is not None:
            print("Inserted at", index)
    finally:
        await session.close()

* The default declaration list is empty. Each reserved name is unavailable
  through ``get_map`` and ``get_cache`` on this session. Undeclared names,
  wrong queue kinds, paged queues and ``is_ready()`` raise
  ``OperationNotSupportedError``. Use the same element serializer on all
  clients. A poll can remove a value before an application decoder fails.
* Use ``size()``, ``is_empty()``, ``peek()``, ``poll()``, ``offer()`` and
  ``append()`` or the deque methods above. A capacity or retry response
  returns ``False`` for an offer and ``None`` for an insertion index. The
  client never resubmits the request. Signed indexes include zero and
  negative values.
* Zero TTL selects the backing cache default. Verify QueueOffer v2 and
  expiry behavior separately before enabling ``expiry=True``. Positive
  whole milliseconds and -1 (never expire) require that setting. On CE
  26.10 a peek can briefly return ``None`` during head expiry while the
  index advances to a surviving item. Each call reports one observation.
* Aliases share a dedicated connection. Release preserves data. Clear
  removes the contents and an external truncate leaves the handle usable.
  Destroy targets the backing cache by name and requires a CacheService
  acknowledgement. Coordinate destruction with other writers. Reprovision
  the Java index before reacquiring a destroyed queue.
* Connection loss retires the handle. Reacquire it explicitly. A lost
  confirmation after an offer, poll, clear or destroy raises
  ``WriteOutcomeUnknown``. Cancellation after dispatch keeps
  ``asyncio.CancelledError`` with that uncertainty as its cause. Check
  authoritative state before taking further action.

The live proof uses stock CE 26.10 on a loopback POF proxy and POF
storage. Qualify other deployments independently.

Topics and publishers
---------------------

Both gRPC v1 and :ref:`native Extend <extend-topics>` support publishing
a value or an ordered batch. The proxy must provide TopicService.
Create the receiving group or subscriber before publication when the
messages must be retained for that consumer.

.. code-block:: python

    news = await session.get_topic("news")
    publisher = await news.create_publisher(channel=0)
    try:
        result = await publisher.publish_many(["first", "second"])
        if not result.successful:
            print(result.accepted_count, result.topic_full, result.statuses)
    finally:
        await publisher.close()

``publish(value)`` and ``publish_many(values)`` return a ``PublishResult``.
The default channel is zero. To override it on one call, pass
``channel=n`` with ``0 <= n < publisher.channel_count``. Calls on one
publisher are serialized. Ordering applies within a channel only.

Check ``successful`` before treating a batch as complete. The proxy can
report a full topic, accept only a prefix or report an individual error.
``statuses`` records each reported position or error in submission order.
``remaining_capacity`` is the server's observation at publication. There
is no automatic retry of unreported values. A lost reply can leave the
outcome unknown. Null values and empty batches are rejected.

On gRPC, each publisher has its own stream on the existing session channel.
``close()`` waits for an in-flight publish and the child close acknowledgement
within the request timeout. It leaves other children and the topic usable.
``await news.release()`` retires the shared local handle and its children.
``await news.destroy()`` removes the topic remotely for all clients.
Obtain fresh handles after a stream fails.

Topic counts and lifecycle
~~~~~~~~~~~~~~~~~~~~~~~~~~

``await news.get_channel_count()`` asks the service for the current count.
``await news.get_remaining_messages("workers")`` counts uncommitted messages
for the durable group across all channels. Pass ``channels=[0, 2]`` to
restrict the count. An empty collection selects all channels. Use distinct
non-negative channel numbers.

.. code-block:: python

    from coherence import TopicLifecycleEvent

    def retired(name: str) -> None:
        print(name, "is no longer active")

    news.on(TopicLifecycleEvent.DESTROYED, retired)
    news.on(TopicLifecycleEvent.RELEASED, retired)

The callback receives the topic name once when the handle retires. A
confirmed remote destroy emits ``DESTROYED``. Local release or loss of the
topic stream emits ``RELEASED``. Closing one child does not retire its
parent. Use ``news.off(event, callback)`` to stop listening. As with queues,
callbacks already scheduled on the event loop can still run.

Subscribers and durable groups
------------------------------

Create a named group **before** publishing messages it should retain. A
subscriber without a group is anonymous. It receives new messages only
while connected.

.. code-block:: python

    news = await session.get_topic("news")
    await news.ensure_subscriber_group("workers")
    subscriber = await news.create_subscriber("workers", complete_on_empty=True)
    try:
        for row in await subscriber.receive_many(10):
            await process(row.value)
            result = await subscriber.commit(row)
            if not result.successful:
                raise RuntimeError((result.status, result.error))
    finally:
        await subscriber.close()

By default, ``receive()`` and ``receive_many(limit)`` wait for data within
the session request timeout. Simple subscribers can receive a successful
empty response from the proxy. In waiting mode the client checks again
after an allocation or populated event, or a bounded delay, under the
same deadline. With ``complete_on_empty=True`` an empty read returns
``None`` or an empty tuple respectively. Receiving advances delivery
without committing. Each row carries the channel, page and offset, and
a UTC timestamp.

Process and commit messages in order **per channel**. Committing a later
position can also acknowledge earlier messages on that channel. Pass
the original element to the subscriber that delivered it. Inspect
``CommitResult`` for already committed, rejected or unowned positions.
An RPC failure raises an exception and may leave the outcome uncertain.
A group subscriber can receive uncommitted messages again after a
disconnect. Make your processing safe to repeat.

``get_owned_channels()`` reports a snapshot of the server assignment.
It can change when subscribers join or leave. Use ``heartbeat()`` to
send an explicit heartbeat during long processing. Closing or cancelling
a dispatched receive retires only that subscriber's connection or stream. Create a new
subscriber to resume a durable group. Closing a subscriber keeps the
group. Only ``destroy_subscriber_group(name)`` deletes the group and
its retained progress, without destroying the topic or other groups.

Waiting for a batch
~~~~~~~~~~~~~~~~~~~

``receive_wait(max_messages=1)`` waits for a nonempty tuple of up to that many
elements even if the subscriber uses ``complete_on_empty=True``. It leaves
the normal receive mode unchanged. Only a confirmed empty response allows
another request. A single deadline includes waiting for another operation
on the subscriber, any backoff and all receive requests.

.. code-block:: python

    from coherence import request_timeout

    async with request_timeout(15):
        batch = await subscriber.receive_wait(10)

This consumes messages. There is no non-consuming topic peek. Process each
element before committing it. A timeout raises ``TimeoutError``.

Positions and seek on gRPC
~~~~~~~~~~~~~~~~~~~~~~~~~~

``await subscriber.get_heads([0, 2])`` returns a dictionary mapping selected
channels to ``TopicPosition`` values. Omitting the argument first obtains the
current assignment. The assignment can change between the two calls.
``get_last_committed()`` returns the service's last committed positions.
A channel can be absent. For a specific position, use
``await subscriber.is_position_committed(channel, position)``.
Each operation observes the service independently.

.. code-block:: python

    committed = await subscriber.get_last_committed()
    if 0 in committed:
        result = await subscriber.seek(0, committed[0])
        print(result.seeked_to, result.head)

Use a position from the same topic and channel. A position has a signed
64-bit page and a signed 32-bit offset. The service can adjust a requested
position. Inspect both the actual position and the returned next head.
Seeking changes delivery state and can affect retained progress. Check
the group's committed positions before resuming. Python sends no implicit
commit and exposes no topic tails operation.

Receives, seeks and explicit commits run one at a time on a subscriber.
Finish processing earlier deliveries before seeking. A successful seek
invalidates earlier delivery receipts on that channel, including commits
waiting behind it. Receive a fresh element before committing. Cancelling or timing
out a dispatched position change retires that subscriber because the
remote outcome is uncertain. Other subscribers keep their streams.

**Delivery after seek.** In a two-message Java check, the subscriber
committed the first, received the second and sought back to the first.
All four tested TopicService releases reported the second message as
the next head. On 15.1.1-0-6, 26.1.0-0-0 and 26.10 the same subscriber
returned empty batches in the observation window. Reopening the group
delivered the uncommitted second message. On build 86 the same subscriber
delivered it after an initial empty batch. The client never reopens a
subscriber automatically or synthesizes a message from a seek result.

Choosing a serializer
---------------------

Messaging uses the session serializer. JSON is the default. Select POF
when creating the session and use explicit numeric widths, just as for
a POF cache. For example, these two values have different Java types.

.. code-block:: python

    from coherence import Options, Session, pof

    session = await Session.create(Options(ser_format="pof"))
    try:
        queue = await session.get_queue("typed-jobs")
        await queue.offer(pof.Int32(1))  # Integer
        await queue.offer(pof.Int64(1))  # Long
    finally:
        await session.close()

For registered classes, supply the application's ``pof_context`` in
``Options`` and configure compatible type IDs and indexed fields on
the server. A session snapshots its registrations. An explicit context
rejects unknown type IDs. Without a context, the general POF reader can
return structural ``UserType`` records for supported indexed values.
Use ``with_changes(...)`` on an evolvable object when editing it to
retain unread fields.

A malformed or incompatible value raises a decoding error. A destructive
poll may already have removed the item. Use ``peek()`` to inspect a queue
head without consuming it. A failed topic receive retires the subscriber
without committing any elements of that batch. Reopen a durable group
with a compatible reader to resume from its committed positions.
There is no automatic serializer fallback or retry on conversion failure.

.. _extend-topics:

Native Extend Topics
--------------------

Use the same public handles on an explicit Extend POF session. This example
assumes a dedicated local proxy and a fresh topic. For a remote proxy, use
verified TLS as described in :doc:`sessions`.

.. code-block:: python

    from coherence import ExtendOptions, Options, Session, Transport, pof

    options = Options(
        transport=Transport.EXTEND,
        extend=ExtendOptions(port=9099, plaintext=True),
        ser_format="pof",
    )
    session = await Session.create(options)
    try:
        news = await session.get_topic("example-news")
        await news.ensure_subscriber_group("audit")
        publisher = await news.create_publisher()
        result = await publisher.publish(pof.Int64(9007199254740993))
        if not result.successful:
            raise RuntimeError(result.statuses)
        subscriber = await news.create_subscriber("audit")
        (row,) = await subscriber.receive_wait()
        print(row.value, row.channel, row.position)
        commit = await subscriber.commit(row)
        if not commit.successful:
            raise RuntimeError(commit.status)
    finally:
        await session.close()

The durable group survives session close. To remove it and its retention
state, explicitly call ``await news.destroy_subscriber_group("audit")``
when no other clients need it.

Each topic, publisher and subscriber negotiates Messaging 3, TopicService 1
and NamedTopic 1 on its own connection, using the session's routing, trust
and POF registrations. The initial cache handshake offers only cache
protocols. A rejected Topics negotiation raises ``OperationNotSupportedError``
and leaves caches usable. While a topic is active, ``session.capabilities``
reports ``extend_topic_service_version`` and ``extend_named_topic_version``.
These are independent of the cache connection's readiness and generation.

* Use the group, count and lifecycle methods above. Local ``close()`` and
  ``release()`` retire connections without a remote acknowledgement.
  Closing a topic closes its children. Await ``destroy()`` for remote
  destruction. An event can arrive before the service acknowledgement.
* One publish or receive accepts up to 65,536 elements. The publisher
  also enforces the proxy's byte limit and the 16 MiB frame limit. A
  partial reply reports only the confirmed prefix. Check ``successful``
  and the returned positions. There is no automatic resubmission.
* Use ``get_owned_channels()``, ``heartbeat()``, ``get_last_committed()``
  and ``is_position_committed()`` on the simple subscriber. An anonymous
  subscriber can report an empty assignment. ``get_heads(channels=None)``
  selects populated channels from the current assignment, or all topic
  channels for an anonymous subscriber. An explicit empty collection returns
  an empty dictionary. Explicit channels must belong to the subscriber.
  The returned head offset is ``-1``, a boundary suitable for seeking before
  the first retained element. Empty channels are omitted. This profile has no peek,
  tails, manual allocation, subscriber filters, transformers or automatic
  commit. :ref:`Native Extend queues <extend-queues>` use the cache protocol.
* Commit the exact element delivered to this subscriber. Loss of a
  channel, a connector disconnect or redelivery invalidates the old
  receipt, even if the same channel and position return. A stale receipt
  raises ``ValueError`` before commit. Assignment can change during a
  commit, so check its status. A subscriber tracks up to 65,536 outstanding
  deliveries. Exceeding the limit retires it without committing the batch.
* One request deadline, capped at ten seconds, includes waiting for
  admission and any polling after confirmed empty receives. A timeout
  before dispatch sends nothing. An interrupted exchange retires that
  handle. A lost or malformed publish or commit confirmation raises
  ``WriteOutcomeUnknown``. Cancellation after dispatch preserves
  ``asyncio.CancelledError`` with that uncertainty as its cause for writes.
  Reacquire a lost handle and check group progress. The client never
  migrates pending deliveries or replays a write.

Native position seek
~~~~~~~~~~~~~~~~~~~~

``subscriber.seek(channel, position)`` is disabled by default on native
Extend. Enable it only after qualifying post-seek delivery and durable
rollback on the actual proxy and storage deployment:

.. code-block:: python

    endpoint = ExtendOptions(
        host="127.0.0.1", port=7574, plaintext=True, verified_topic_seek=True
    )

``verified_topic_seek`` is an explicit deployment declaration. Negotiating
NamedTopic 1 or successfully inspecting heads does not establish working
seek semantics. Stock CE26.10 can acknowledge a seek while subsequent
simple receives remain empty despite retained messages. Without the
declaration Python raises ``OperationNotSupportedError`` before sending
seek, leaving the subscriber usable. The gRPC admission defaults are unchanged.

Use an observed position from the same topic/channel, including a head's
``-1`` offset. Python checks current ownership, sends one seek, validates
the returned actual position and next head, and for a named group verifies
that the actual committed watermark is not ahead of the seek position.
These steps share one deadline and the subscriber's receive/commit lock.
An assignment change, including a disconnect followed by reassignment of
the same channel, invalidates the operation's ownership evidence. A confirmed
seek revokes old receipts only on that channel. It does not commit a new
delivery or reopen the subscriber.

A lost or malformed mutation reply, or an unverified watermark after an
acknowledgement, retires only that subscriber and reports
``WriteOutcomeUnknown``. Cancellation retains ``CancelledError`` with
uncertainty as its cause. No seek is replayed. Other handles remain usable.
Cancellation while waiting for admission sends nothing and leaves the
subscriber open.

The public API qualification uses separate fresh gRPC and Extend sessions
on these exact development snapshots: CE26.1
``26.1.0-0-1-20270102.034757-77``, CE26.10
``26.10.1-20270102.023226-82``, and ``27.01-20270102.042541-104``.
It covers partial and drained replay without new publication, exact
positions, backwards progress, and independent Java restart. CE26.1 build77
can retain a stale remaining-message count after rollback; the check uses
the actual committed watermark and reopened suffix instead. This is not a
GA release claim. Tests are in ``tests/extend_navigation.py``; supply an
independently checked ``EXTEND_SEEK_PROFILE`` manifest of the core and gRPC
provider paths and SHA-256 digests. Stock heads and default refusal controls
remain in the regular native Topics suite.

The stock CE 26.10 test uses a three-channel paged topic on a loopback
POF proxy. Java and Python exchange wide Long values in both directions.
The test checks restart, reassignment, explicit commits, lost confirmation
and cache isolation. Other deployments require independent verification.

gRPC service availability
-------------------------

These results apply to the indicated Coherence CE builds, using the default
scope and a plaintext loopback connection. Each positive cell covers both
JSON and POF strings, with separate POF checks for Integer, Long, Boolean
and the registered Account type. A successful cache connection alone
cannot establish messaging support.

.. list-table::
   :header-rows: 1

   * - CE build
     - QueueService v1
     - TopicService v1
   * - 14.1.2-0-10
     - FIFO, deque, paged queue
     - Init rejected (FAILED_PRECONDITION)
   * - 15.1.1-0-6
     - FIFO, deque, paged queue
     - Publish, receive, commit
   * - 26.1.0-0-0
     - FIFO, deque, paged queue
     - Publish, receive, commit
   * - 26.10
     - FIFO, deque, paged queue
     - Publish, receive, commit
   * - 27.01-SNAPSHOT builds 78 and 86
     - FIFO, deque, paged queue
     - Publish, receive, commit

The insertion index, readiness and lifecycle checks cover all five release
lines through build 86. Per-offer expiry was verified on the four lines
from 15.1.1-0-6 onwards. The 14.1.2-0-10 checks verify local rejection and
continued access to the original item.

The probe opens a separate bidirectional ``ProxyService.subChannel`` for each
service on a live v1 cache session's channel. Its first request names either
``QueueService`` or ``TopicService`` and carries the session scope and format.
Both requested and minimum protocol versions are 1. The probe checks the
negotiated version and correlates each result and terminal ``Complete`` or
``Error`` by request ID. An unsolicited lifecycle event has ID zero and
cannot acknowledge an operation.

The `Go client at 83d7df8 <https://github.com/oracle/coherence-go-client/tree/83d7df8de1c5fbbc80bb886bad06299b63e00301/coherence>`_
provides JSON queues, deques, publishers and subscribers over v1. A separate
JSON check on build 78 exchanged items in both directions with that client
for all three queue kinds and a single topic channel. The
`JavaScript queue API <https://github.com/oracle/coherence-js-client/blob/7e4c2177cad75c876317baeb82d0e866664d1162/src/named-queue.ts>`_
also exposes signed positions on successful insertion. There is no
v0 messaging fallback. An unsupported service or format must fail explicitly.
A POF session must never switch to JSON to obtain a handle.

What the Java peer checks
-------------------------

* **Queue ordering and absence.** Python offers two values and Java removes
  them in order, then Java offers two and Python removes them. The deque
  case exercises both ends. Empty polls and peeks check the wire presence
  flag. Requesting a deque over an existing FIFO produces an error and
  the original FIFO remains usable.
* **Stream lifetime.** After an acknowledged offer, the probe cancels the
  queue stream and reopens it. A fresh ensure by name finds the item once
  and the next poll is empty. This exercises a known outcome. An interrupted
  offer with an unknown outcome could already have changed the queue.
* **Topic acknowledgements.** A durable group exists before publication.
  Python checks the accepted count and both individual positions of a batch
  on channel zero. Java checks the values and positions in order and commits.
  In the other direction Python uses a simple subscriber with
  ``completeOnEmpty``, checks the positions reported by Java, and commits
  each channel and position. Java confirms zero remaining messages for
  that group. This establishes order within one channel only.
* **Schema evolution.** A second Java peer sends an Account v2 with a
  balance above 9,007,199,254,740,992 and a currency field. Python edits the
  balance using a v1 registration. Java checks the exact updated balance
  and retained currency in each queue kind and on a separate output topic.
  Both peers check Integer and Long independently, and compare topic
  positions in both directions.
* **Cleanup.** The probe destroys queues, closes publisher and subscriber
  proxies by ID, and destroys topics by name. A cache used before the probe
  still returns its original value, including after failed topic negotiation.

The probe uses fixed generated bindings from build 78 across all five
release lines. The internal dispatcher creates each service stream on
demand, using the session's channel and TLS settings. It limits each
stream to 256 pending operations and 16 MiB of unsent requests and
buffered results combined. A cancelled request retires its ID. If a
stream fails, outstanding operations fail and a later open negotiates
a new stream. No operations are replayed.
