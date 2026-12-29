..
   Copyright (c) 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Queue, deque and topic interoperability
=======================================

JSON queues and deques
----------------------

A v1 session can open a FIFO or paged queue. Both support the same
non-blocking operations. Choose a distinct name for each queue kind.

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

A session shares one active handle per name. ``release()`` retires that
handle locally for all its users. ``clear()`` removes the contents and
``destroy()`` removes the queue for all clients. After destruction or a lost
stream, acquire a fresh handle by name. A timeout or cancellation while
offering or polling can leave the remote outcome unknown. Check application
state before retrying. The client never replays these operations.

Public queue operations require JSON. The following protocol assessment
also covers test-only operations and POF strings.

Service availability
--------------------

These results apply to the indicated Coherence CE builds, using the default
scope and a plaintext loopback connection. Each positive cell covers both
JSON and POF strings. A successful cache connection alone cannot establish
messaging support.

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
   * - 27.01-SNAPSHOT build 78
     - FIFO, deque, paged queue
     - Publish, receive, commit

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
`JavaScript client at 6a5ce2f <https://github.com/oracle/coherence-js-client/tree/6a5ce2f16e058e55bfc37e1307b922878c5740a5/src>`_
uses the v0 cache service and has no equivalent messaging API. There is no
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

Proposed increments and acceptance tests
----------------------------------------

1. **Service negotiation and dispatch** (internal transport in #413). Open
   service streams on demand. Test v0 and unsupported service rejection,
   scope and TLS propagation, concurrent requests, deadlines, cancellation
   and late responses. Fail outstanding calls when their stream closes.
   After reconnect, negotiate again and reject stale IDs. Check that
   unrelated streams remain usable and session close retires all handles.
2. **FIFO and paged queues** (#414). JSON offer, peek, poll and size. Repeat
   the Java exchange with empty, false, zero and rejected offers. Define
   null handling explicitly. Test local release separately from remote
   destruction and same-name recreation. Interrupt an offer and a destructive
   poll before the reply and surface uncertainty without automatic replay.
3. **Deque ends** (#415). Extend the ordering checks to mixed head and tail
   operations from two clients. Check empty reads, wrong-kind opens and
   cancellation during a poll. Verify the surviving handle after peer release.
4. **Topic publishers.** Test channel selection and ordering per channel,
   partial acceptance, capacity limits and per-value errors. Close a
   publisher with work outstanding and check the topic and sibling handles.
   Loss of a publish reply must not trigger a blind retry.
5. **Subscribers and groups.** Cover empty and blocking receives, cancellation,
   heartbeats, ownership transfer, rejected commits and resumption from a
   committed position. Verify redelivery of uncommitted messages. Keep
   subscriber close, group deletion and topic destruction distinct.
6. **Opt-in POF.** Repeat the exchanges with registered types, schema
   evolution and unknown types. Check malformed values and conversion
   failures against Java before advertising POF support. Keep the server's
   serialization policy intact.
