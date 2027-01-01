..
   Copyright (c) 2027, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Coherence Concurrent and Python workers
=======================================

**Use an entry processor for a change confined to one key.** Use queues
or topics to distribute work across processes.
If a Python worker must share a Java named counter or flag, evaluate typed
atomics first. Defer new services until an application identifies the
invariant it needs to protect and what must happen when a worker disappears.

The requests for `queue controls`_, `subscriber controls`_ and `guarded updates`_
are covered in the Python source tree. The issues reviewed for `Python #565`_
did not identify a workload that requires another distributed primitive.
Check your installed client and deployed services before using these examples.

What a worker can use today
---------------------------

**Count attempts or change one job's state.** On an existing JSON entry
with a numeric ``attempts`` field, increment the value where the entry lives.
On a separate string-valued map, use a conditional replacement to claim
a specific pending revision. These examples are independent.

.. code-block:: python

    from coherence.processor import Processors

    attempts = await jobs.invoke(job_id, Processors.increment("attempts", 1))
    claimed = await states.replace_mapping(job_id, "pending:7", "running:7:worker-a")

The increment returns the new value by default. The replacement returns
a boolean. Two workers racing to replace the same pending revision cannot
both win unless that state is restored. Use a fresh revision for a new
attempt. A worker that stops after claiming the job leaves the application
responsible for recovery. The claim cannot stop an old worker from calling
an external service. Neither call makes the pair transactional. See
:doc:`entryprocessing` for processor scope and :doc:`view-contracts` for
guarded writes.

**Hand off a job.** With QueueService v1, use a FIFO or paged queue, or a
deque for both ends. A successful ``poll()`` removes the item. A lost reply
can therefore lose the work, and an offer TTL only controls how long the
item stays queued. A pool of queued tokens cannot reclaim a token from a
dead worker.

**Resume after a worker stops.** With TopicService v1, create a durable
group before publishing, process in channel order and commit the original
element on the subscriber that received it. Inspect the commit result.
A crash between writing the output and committing can repeat the work.
Use an application job ID to make the output safe to repeat. On loss of
the subscriber stream, open a new subscriber for that group. See
:doc:`messaging` for availability and recovery. Queue and topic support
are negotiated separately.

Which remote contracts exist
-----------------------------

* **Python, JS and Go over gRPC.** The clients expose entry processors,
  queues, deques and topics. See `JS processors`_, `JS queues`_ and the
  `Go assessment`_. Python and `JS subscribers`_ commit the received
  element. `Go topics`_ take the channel and position explicitly. None of
  these clients exposes Java named atomics, distributed permits or a proxy
  task service.

  The `Java schemas`_ and `protocol providers`_ at ``ef8fec0a`` expose cache,
  queue and topic operations. `ConcurrentServiceFactory`_ returns an empty
  service list even when the Concurrent module loads. The reviewed source
  has no dedicated request for a named atomic, semaphore, latch, lock or
  task submission. A custom deployment could add one.
* **Java Concurrent.** A local atomic acts inside one JVM. For a remote
  long, `Atomics`_ initializes a named map entry and `RemoteAtomicLong`_
  invokes a Java function against it. Java also configures an Extend
  `ConcurrentProxy`_ and exercises remote locks and permits in the
  `lock tests`_ and `semaphore tests`_. `RemoteLock`_ combines map operations
  with a local synchronizer and a listener. The `Cleaner`_ handles member
  departure. Access to a map alone supplies neither these client behaviors
  nor a portable encoding of Java functions.
* **Extend cache locks.** The `Java cache`_, `C++ cache`_ and `.NET cache`_
  send per-key lock and unlock requests, reject ``LOCK_ALL`` and deprecate
  remote locking. The request names a cache key. It grants no ownership
  of a Java Concurrent named lock.
* **Remote execution.** The Extend `Java query`_, `C++ query`_ and
  `.NET query`_ send one invocable to the connected proxy, reject a supplied
  member collection and return a single result under the client's local
  member identity.
  Java's `TaskExecutorService`_ separately coordinates registered executors
  and can look up a task by ID. Python's ``cache.invoke()`` runs an entry
  processor. It cannot submit a Python callable to either service.

Priorities for new work
-----------------------

1. **Evaluate named atomics first.** A Python worker might need to change
   the same rollout flag or sequence that a Java service already uses.
   Limit the first proposal to the required type, either boolean or a
   signed 32-bit or 64-bit integer. Specify get, set, exchange and
   compare-and-set, plus integer addition. Specify whether each operation
   returns the old or new value and preserve Java overflow behavior.
   A shared value has no thread owner. Agree on scope, type, concurrent
   initialization and how a client detects deletion and recreation of the
   same name. Reopening must never silently reset it. Exclude reference
   identity, arbitrary functions and gap-free sequence guarantees.
2. **Defer waiting primitives.** For a batch waiting on its
   last shard, evaluate a one-shot latch. For a quota shared by multiple
   worker processes, evaluate a semaphore. Use ``asyncio.Semaphore`` when
   the limit applies only to tasks on one event loop.

   * A latch needs an initial count and generation. Java's
     `RemoteCountDownLatch`_ signals waiters on deletion. After a listener
     gap, recheck authoritative state for that generation. Cancelling a
     wait must leave the count unchanged. A lost countdown reply cannot
     safely be retried as a second decrement.
   * For permits, define capacity, release rights and reclamation on
     disconnect. Java's `RemoteSemaphore`_ allows another thread to
     release a permit. A lease tied to one borrower would be a different
     contract. Specify its clock, renewal and expiry, and reject late
     releases against a reassigned permit. Never assume a timed-out
     acquisition failed to obtain the permit.
3. **Defer locks and proxy tasks.** Track the server prerequisites in
   `Python #497`_ and reuse the `managed operations proposal`_. `Java #267`_
   addresses trigger ownership only. See :doc:`extend-contracts` for the
   separate deployment checks.

   * A critical section spanning calls needs an explicit owner. Java's
     `LockOwner`_ uses a member UUID and thread ID. Unrelated asyncio tasks
     can share a thread. Specify reentrancy and release rights, detect
     ownership loss and require the protected resource to reject stale
     owners using a fencing token. An expiring cache entry cannot enforce
     that check on an external system.
   * For a task such as running a registered report at the proxy, require
     a caller authorized for that task, argument and result schemas, a
     submission ID and retained status. Distinguish a cancellation request
     from confirmed cancellation or completion. After reconnect, look up
     that submission or report an unknown outcome. Cancellation cannot undo
     prior side effects. Scheduling and member fan-out remain out of scope.

Conditions for a follow-up
--------------------------

Require a concrete caller, an example that existing operations cannot
express and a Java-supported contract. Agree on a negotiated endpoint or
fixed, registered server-side processors with a supported object layout.
Do not write directly to internal Concurrent maps. Verify each eligible
proxy and storage owner, including after failover. These source references
alone do not establish support in a released deployment.

For any future API, use one deadline across admission, dispatch and waiting.
A caller cancelled before dispatch sends nothing. After dispatch, timeout,
cancellation or session loss can leave a mutation or grant indeterminate.
Bound outstanding waits and let unrelated calls progress. Reconcile a
late grant against the original request and object generation before any
release. Never replay an uncertain operation or silently reacquire on
reconnect. Reading a counter after other writers have changed it cannot
recover a lost increment result. A stronger guarantee needs a stable operation
ID, authoritative status and an explicit retention period.

Split each approved primitive into its own issue with an upstream contract
and a deployment to test. Have Java and Python operate on the same object
and observe state independently. Race initialization and compare-and-set,
check signed boundaries, lose a reply after a mutation, cancel during a
grant, replace the proxy, and recreate the object before a delayed release.
For tasks, verify denied submissions and loss of the result after a side
effect. These are acceptance criteria for future work. No implementation
is approved by this assessment.

.. _`Python #565`: https://github.com/oracle/coherence-py-client/issues/565
.. _`queue controls`: https://github.com/oracle/coherence-py-client/issues/453
.. _`subscriber controls`: https://github.com/oracle/coherence-py-client/issues/454
.. _`guarded updates`: https://github.com/oracle/coherence-py-client/issues/486
.. _`Python #497`: https://github.com/oracle/coherence-py-client/issues/497
.. _`Java #267`: https://github.com/oracle/coherence/issues/267
.. _`Go assessment`: https://github.com/oracle/coherence-go-client/blob/2b5be6eb1b09ea0616027f83db386ba646becbd9/docs/concurrent-assessment.md
.. _`managed operations proposal`: https://github.com/oracle/coherence-go-client/blob/2b5be6eb1b09ea0616027f83db386ba646becbd9/docs/managed-remote-operations-proposal.md
.. _`Go topics`: https://github.com/oracle/coherence-go-client/blob/2b5be6eb1b09ea0616027f83db386ba646becbd9/coherence/topics.go#L570
.. _`JS subscribers`: https://github.com/oracle/coherence-js-client/blob/ef0733869aa29a0b566c3fa811426e169267f0cd/src/topic-subscriber.ts#L166
.. _`JS queues`: https://github.com/oracle/coherence-js-client/blob/ef0733869aa29a0b566c3fa811426e169267f0cd/src/session.ts#L815-L831
.. _`JS processors`: https://github.com/oracle/coherence-js-client/blob/ef0733869aa29a0b566c3fa811426e169267f0cd/src/processors.ts#L950
.. _`Java schemas`: https://github.com/oracle/coherence/tree/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-grpc/src/main/proto
.. _`protocol providers`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-grpc-proxy-common/src/main/resources/META-INF/services/com.oracle.coherence.grpc.GrpcServiceProtocol
.. _`ConcurrentServiceFactory`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-grpc-proxy-common/src/main/java/com/oracle/coherence/grpc/proxy/common/concurrent/ConcurrentServiceFactory.java
.. _`Atomics`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/atomic/Atomics.java#L227-L233
.. _`RemoteAtomicLong`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/atomic/RemoteAtomicLong.java#L245-L258
.. _`ConcurrentProxy`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/resources/coherence-concurrent-client-config.xml
.. _`lock tests`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/test/functional/concurrent/src/main/java/concurrent/locks/AbstractClusteredRemoteLockExtendIT.java
.. _`semaphore tests`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/test/functional/concurrent/src/main/java/concurrent/AbstractClusteredRemoteSemaphoreExtendIT.java
.. _`RemoteLock`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/locks/RemoteLock.java
.. _`LockOwner`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/locks/LockOwner.java#L50-L55
.. _`RemoteSemaphore`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/RemoteSemaphore.java#L180-L187
.. _`RemoteCountDownLatch`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/RemoteCountDownLatch.java
.. _`Cleaner`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/internal/Cleaner.java#L103-L130
.. _`TaskExecutorService`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-concurrent/src/main/java/com/oracle/coherence/concurrent/executor/TaskExecutorService.java
.. _`Java cache`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-core-components/src/main/java/com/tangosol/coherence/component/net/extend/RemoteNamedCache.java#L821-L835
.. _`C++ cache`: https://github.com/oracle/coherence-cpp-extend-client/blob/1a0be9cf22739512f90554f733561711ddb67d7b/src/coherence/component/net/extend/RemoteNamedCache.cpp#L479-L518
.. _`.NET cache`: https://github.com/oracle/coherence-dotnet-extend-client/blob/c26d251af977c5bc71bc7097e4c0132e094ff12c/src/Coherence/Net/Impl/RemoteNamedCache.cs#L1267-L1285
.. _`Java query`: https://github.com/oracle/coherence/blob/ef8fec0acfaeffdfa0778b346fb239ae7cb1cbd8/prj/coherence-core-components/src/main/java/com/tangosol/coherence/component/net/extend/remoteService/RemoteInvocationService.java#L229-L258
.. _`C++ query`: https://github.com/oracle/coherence-cpp-extend-client/blob/1a0be9cf22739512f90554f733561711ddb67d7b/src/coherence/component/net/extend/RemoteInvocationService.cpp#L38-L66
.. _`.NET query`: https://github.com/oracle/coherence-dotnet-extend-client/blob/c26d251af977c5bc71bc7097e4c0132e094ff12c/src/Coherence/Net/Impl/RemoteInvocationService.cs#L90-L116
