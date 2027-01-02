..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Caches
======

Once a Session has been obtained, it is now possible to begin working with
`NamedMap` and/or `NamedCache` instances.  This is done by calling either
`Session.get_map(name: str, cache_options: Optional[CacheOptions] = None)` or
`Session.get_cache(name: str, cache_options: Optional[CacheOptions] = None)`.
The `name` argument is the logical name for this cache.  The optional `cache_options`
argument accepts a `CacheOptions` to configure the default time-to-live (ttl)
for entries placed in the cache as well as allowing the configuration of near
caching (discussed later in this section).

.. code-block:: python

  # obtain NamedCache 'person'
  cache: NamedCache[int, Person] = await session.get_cache("person")

Conditional expiry
~~~~~~~~~~~~~~~~~~

A single ``put`` supports a time to live on both protocols. For
``put_if_absent``, omitting ``ttl`` or passing ``None`` selects the cache
handle's default. Passing ``ttl=0`` explicitly selects the server default.

On gRPC v1, nonzero TTLs (including ``-1`` for no expiry) require
explicit qualification for ``put_if_absent`` and ``put_all``. This applies
to JSON, typed POF and encoded POF. Affected proxies can store nulls
on a `bulk write <https://github.com/oracle/coherence/issues/234>`_
or ignore the TTL on a
`conditional insert <https://github.com/oracle/coherence/issues/235>`_.
Both operations can report success. With no qualification the client
raises ``ValueError`` before sending the mutation. v0 behavior is unchanged.
Direct ``put_all`` defaults to zero independently of the handle default.

.. _verified-v1-expiry:

Qualifying a running proxy
~~~~~~~~~~~~~~~~~~~~~~~~~~

Qualify each operation independently. First verify the running proxy
implementation and backing service in an isolated deployment. Check stored
bytes and absolute expiry for inserts and overwrites. Also check that an
existing non-null mapping retains both its value and expiry after a
conditional put, and that a mapped null can be replaced. Obtain each
verified member's Coherence UUID from the operator as 64 hex digits.

.. code-block:: python

    from coherence import Options, Session, VerifiedV1Expiry

    async def open_orders(verified_uuid):
        policy = VerifiedV1Expiry(verified_uuid, bulk=True, conditional=True)
        session = await Session.create(Options(verified_v1_expiry=[policy]))
        return session, await session.get_cache("orders")

Enable only the operations you verified. The client copies the list at
construction. Supply a new session configuration when members restart.
``cache.cache_service_info`` reports the current protocol, member UUID
(if available), ``bulk_expiry`` and ``conditional_expiry``. These flags
describe local policy. Never add a member based solely on these diagnostics,
its version label or its numeric member ID.

The client checks the UUID in the actual cache stream's handshake.
Reconnection replaces that permission. Unknown members remain blocked.
A queued request that loses its qualification fails without replay. A
failure after dispatch can leave writes applied. There is no fallback to
another protocol or follow-up expiry operation. On a verified v1 proxy
use ``-1``, zero or a positive whole number of milliseconds up to
2,147,483,647. A separate read followed by a put cannot guarantee
atomic insertion.

To give ordinary writes a two-second default expiry, set the option when
first obtaining the cache.

.. code-block:: python

  cache_options = CacheOptions(default_expiry=2000)
  cache: NamedCache[int, Person] = await session.get_cache("person", cache_options)

Choosing keys
=============

Key listeners and near caches use the serialized key. In JSON, boolean
``True``, integer ``1`` and floating-point ``1.0`` are distinct even though
Python considers them equal. Register each key separately. A Python
``set`` or ``dict`` can merge equal keys before the client sees them.

Keep one key schema across writers and readers. Use the same JSON aliases,
field order and numeric representations. Whitespace and equivalent JSON
string escapes do not affect matching. Key routing preserves tagged
numbers and every serialized field, including fields ignored by a Python
class's equality method. A decoded key can lose that information, so
do not reuse a decoded key for a write unless its encoding is reproducible.

JSON bulk requests
~~~~~~~~~~~~~~~~~~

Direct ``put_all`` captures the original entry sequence and value references,
then serializes all keys before encoding any values. An application value
encoder cannot remove, append, reorder or redirect those admitted entries by
editing the caller's dictionary. Local write invalidation uses those submitted
key frames, including for independent typed and encoded near readers; it
does not re-encode keys changed by an application encoder. Values are not deep-copied: applications must
still avoid modifying the referenced value objects during encoding.

If several Python objects encode the same key, ``get_all`` requests it once.
Other bulk operations reject duplicate targets before dispatch. This
includes ``put_all``, explicit key sets for ``invoke_all`` and ``aggregate``,
``Filters.for_keys`` and the maps inside conditional and versioned bulk
processors. Integer ``1`` and string ``"1"`` keep their types inside those maps.

The client checks that bulk keys can be decoded and encoded again with
the same JSON identity. Registered keys must also retain their public
instance fields. A repeated key in a ``get_all`` or ``invoke_all``
reply, or a key outside the explicit request, raises ``ValueError``.
Missing rows are allowed. A direct stream can deliver valid rows before
an error. Near readers wait for a complete, validated batch before
admitting any of its rows. An error does not undo a server-side mutation.

Use POF throughout when the same cache can contain both Java Integer and
Long keys of equal value. A proxy can present both as the same JSON token.
No listener or local cache can recover the original width from that token.

.. _cache-bundlers:

Bundling concurrent reads
=========================

Use a read bundler when several tasks need individual keys from the same
cache at about the same time. The bundler combines overlapping calls into
a remote ``GetAll``. It bypasses near caches and never buffers writes.
Both bundlers work on gRPC and native Extend, including encoded POF
handles. On Extend, each call freezes the key and its routing association
before waiting. The complete serialized key identifies the entry.
Only gRPC accepts the ``metadata`` argument.

.. code-block:: python

    import asyncio

    async def load_accounts(cache, account_ids):
        async with cache.read_bundler(max_size=64, delay_millis=2) as reads:
            results = await asyncio.gather(*(reads.get(key) for key in account_ids))
            return [result.value for result in results if result.present]

``max_size`` counts callers, including duplicates, and must be between 1
and 1,024. Each collection window starts with its first caller. The batch
closes at capacity or after ``delay_millis`` (a positive signed 32-bit
integer). Later callers start another batch even if the previous request
for their key is still running. These are per-batch limits. Bound the
number of tasks in your application to limit simultaneous batches.

Only one request key is sent for each serialized identity. Every caller
gets its own decoded result. Check ``result.present`` to distinguish
a stored null from a missing key. Both have ``result.value is None`` on
a typed handle. With ``cache.encoded().read_bundler(...)``, a stored POF
null returns a present ``PofFrame`` with bytes ``15 64``.

The request timeout includes collection and delivery. You can pass an
absolute event-loop deadline, for example
``await reads.get(key, deadline=asyncio.get_running_loop().time() + 0.5)``.
Cancellation or timeout drops only that caller. When the last caller
leaves, the client stops waiting for the RPC. Supplying gRPC metadata,
for example ``metadata=(("x-request-id", "abc"),)``, always starts a
separate request. On v1 this opens a private CacheService stream for
that read because metadata applies to the entire stream.

A transport error, duplicate reply key or unexpected row fails the batch.
The client never retries or delivers partial results. Value decoding runs
after successful completion, independently for each caller. As with
``get_all``, the client treats an omitted row as a miss. A proxy that
silently omits a value it cannot convert makes that row indistinguishable
from an absent key. Use values supported by both serializers.

Closing a bundler cancels pending reads and leaves its source handle open. Releasing
or destroying the source cache or closing the session retires its bundlers.

Bundling writes and removals
============================

Use ``cache.write_bundler()`` when concurrent callers need confirmation
without a previous value. Each call waits for its batch to finish and
returns ``None``. Removal also succeeds when the key was absent. Use
ordinary ``put`` and ``remove`` when you need the previous value.

.. code-block:: python

    import asyncio

    async def save_accounts(cache, updates, obsolete):
        async with cache.write_bundler(max_size=64, delay_millis=2) as writes:
            await asyncio.gather(*(writes.put(k, v) for k, v in updates))
            await asyncio.gather(*(writes.remove(k) for k in obsolete))

Each bundler dispatches one batch at a time in admission order. Other
writers can interleave. ``max_size`` bounds the number of admitted callers
from 1 through 1,024. Additional calls wait for capacity. Limit the number
of outstanding tasks because callers retain their serialized arguments
while waiting. ``delay_millis`` is a positive signed 32-bit collection window
starting at the first admission. Capacity, a repeated serialized key, a
change between writes and removals, or a change in expiry closes a batch.
Each gRPC call supplying ``metadata`` runs alone. On v1 it uses its own stream.
A native call with :ref:`explicit trace context <extend-tracing>` runs alone
in both read and write bundlers, including on older proxies.

Puts use ``put_all``. Omitting ``ttl`` on a bundled put uses the handle's
configured expiry. Explicit zero requests the service default. Nonzero
values on v1 require :ref:`bulk qualification <verified-v1-expiry>`,
including inherited defaults. For a call with metadata the client checks
the private stream's member before sending the batch. For preframed POF values use ``cache.encoded().write_bundler(...)``
with the same restrictions on typed full listeners as ``encoded().put_all``.

On Extend, zero expiry uses ``PutAll``. Nonzero expiry (including
``-1`` or an inherited default) requires NamedCache 11 or later and the
``PutAllWithExpiry`` processor (POF type 493) on the deployment.
The client checks the negotiated version at dispatch, including after
reconnection. On NamedCache 10 the call fails locally and the worker
remains available for zero-expiry puts and removals. Negotiation alone
cannot certify the installed processor. The native request size and
session queue limits still apply.

Removals use a composite processor on explicit keys. The client requires
one confirmation per key and successful stream completion. An empty set
of live callers sends no mutation. The cache and its independent readers
bypass affected keys while a request is outstanding.

The request timeout includes admission, collection, readiness and the RPC.
You can set ``deadline`` to an absolute event-loop time. Cancellation or
timeout before dispatch drops that caller. After dispatch the worker keeps
waiting for the batch even if one caller leaves. Closing the bundler stops
the worker and fails pending calls without releasing the cache. Closing
the session or releasing the cache also retires the worker. Canceling an
individual Extend write after dispatch raises ``CancelledError`` with
``WriteOutcomeUnknown`` as its cause. Reconcile timed-out writes too.

.. warning::

   A failed batch can have partial effects. A missing or invalid confirmation
   or a transport failure after dispatch raises ``WriteOutcomeUnknown`` and
   retires that bundler. Queued writes fail without dispatch. A caller that
   timed out or was cancelled may also have changed storage. The client never
   replays or rolls back mutations. Check the backing cache before resuming.

   Verify your deployed server before enabling bundling. On affected v1
   proxies a multi-key POF put including Binary or byte-array keys to Java
   storage can acknowledge success while writing nulls under different keys
   (``oracle/coherence#255``). Older v0 proxies can report completion after
   processor failure (``oracle/coherence#253``). Both fixes were verified on
   published 27.01 build 86. See :doc:`extend-contracts` for the server issues.

Near Caches
===========

A near cache stores entries locally after a read. Choose an independent
reader for each consumer or configure the cache handle once for all callers.

Independent readers
~~~~~~~~~~~~~~~~~~~

Open a read-only reader with ``await cache.near()`` on v0 or v1. Each reader
starts empty. Without options, it waits for an acknowledged all-entry
subscription, invalidates on change, holds up to 1,000
entries and expires them locally after 60 seconds. To supply your own
limits, specify a mode and exactly one positive entry or byte
limit. Set ``ttl`` in milliseconds if you also want local expiry.

.. code-block:: python

   from coherence import NearCacheOptions

   cache = await session.get_cache("people")
   options = NearCacheOptions(mode="invalidate", high_units=500, ttl=30_000)
   async with await cache.near(options) as reader:
       person = await reader.get("ada")
       for_key = await reader.get_or_default("ada", "unknown")
       print(reader.stats.hits, reader.stats.bytes)
       async for entry in await reader.get_all({"ada", "grace"}):
           print(entry.key, entry.value)

A POF session also supports an independent reader of original value frames.
The choice of factory selects typed or framed values. Keys stay typed.

.. code-block:: python

   accounts = await pof_session.get_cache("accounts")
   limit = NearCacheOptions(mode="invalidate", high_units_memory=1_048_576)
   async with await accounts.near() as typed, await accounts.encoded().near(limit) as frames:
       account = await typed.get("ada")
       frame = await frames.get("ada")
       print(typed.stats.size, frames.stats.bytes)

Both examples use the same rules for invalidation and admission as the
handle's invalidate mode below. Each reader owns its entries, pending
fills and statistics. Bulk reads finish before returning a detached
iterator. Closing the reader with ``await reader.close()`` is idempotent.
It clears local entries, stops pending reads and rejects new ones with
``RuntimeError``. A batch already returned remains usable. Use ``reader.closed``
to check the lifetime. Releasing or destroying the source, or closing
the session, retires all its readers. A new handle starts empty.

Write through the source cache or its encoded facade. Local mutations
guard all affected readers, including readers opened while a write is
outstanding. Reads through the source keep their original behavior and
statistics. Closing one reader leaves the source, other readers, views
and public listeners active. Compatible subscriptions share a server
registration. If returning to lite delivery requires a new registration,
the readers clear their entries and bypass local reads until acknowledgment.

Present-key invalidation
~~~~~~~~~~~~~~~~~~~~~~~~

Use ``mode="present"`` when a reader holds a small fraction of a busy cache.
The first read of a key waits for an acknowledged lite key subscription
before fetching a cacheable value. This saves event traffic for unrelated
keys at the cost of extra requests on cold reads, including bulk reads.
Use ``mode="invalidate"`` for one subscription covering all entries.

.. code-block:: python

   options = NearCacheOptions(mode="present", high_units=100, ttl=30_000)
   async with await cache.near(options) as reader:
       person = await reader.get("ada")

Typed and encoded readers on the same handle share compatible subscriptions
by serialized key. Each reader releases its interest after a miss, failed fill,
invalidation, eviction, local expiry or close. The last departure schedules
unsubscription. An event or a concurrent local write prevents an older fill
from populating the reader. Reads may bypass admission during recovery or
when too many registrations are pending.

``mode="auto"`` selects ``"present"`` for the lifetime of the reader.
It does not switch strategies as the cache grows.

.. _listener-free-readers:

Listener-free readers
~~~~~~~~~~~~~~~~~~~~~

Use ``mode="none"`` on an independent reader only if stale hits are
acceptable. A common use is reading immutable objects under versioned
keys. A peer can update or remove an entry, the server can expire it,
and the same key can be reinserted while the reader still returns the
old value. Use direct reads when those changes must be visible.

.. code-block:: python

    options = NearCacheOptions(mode="none", ttl=2_000, high_units=200)
    async with await cache.near(options) as versions:
        value = await versions.get("report-v3")

For POF frames use ``await cache.encoded().near(options)``. Choose an
integer ``ttl`` of at least 256 milliseconds and exactly one positive
integer limit, ``high_units`` or ``high_units_memory``. The byte limit
counts serialized keys and values. ``CacheOptions`` rejects this mode
on the shared handle. The default reader continues to invalidate.

The age limit starts when a single or bulk read reserves a fill. It
includes time spent awaiting the server. Hits cannot extend the deadline.
A late response can satisfy the original caller but cannot populate the
front. The reader checks deadlines with a monotonic clock on access.
Expired rows can occupy space until the next operation. This limit bounds
reuse at lookup time. It cannot guarantee the age of server data or
freshness at delivery.

The reader adds no key or filter listener. Writes through its source
handle, including encoded writes, still fence affected reads. A reader
opened during a write bypasses its front until the write settles.
The source keeps its lifecycle stream. An observed truncate or connection
gap clears entries and pending fills. Recovery starts cold. Release,
destruction or session close retires the reader.

Synthetic deletion and logical invalidation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Python has no ``logical`` mode. All event-based modes evict on a delete,
including a synthetic one. v0 does not report expiry. Even a synthetic
delete with ``expired=False`` on v1 cannot establish that a cache loader
will return the same value. Reinsertion may replace that value entirely.
The listener-free option accepts staleness for **every** peer mutation.
It cannot selectively suppress physical evictions.

Handle configuration
~~~~~~~~~~~~~~~~~~~~

Enable a near cache on the handle itself with
``CacheOptions(near_cache_options=...)``. Choose how to handle changes
from the server with ``NearCacheOptions.mode``.

* ``"update"`` is the default. With v1 and JSON, a full listener refreshes
  resident entries on update and removes them on delete. For compatibility,
  v0 ignores this configuration for JSON. POF clients reject update mode.
* ``"refresh"`` on v0 and v1 POF waits for a full all-entry subscription.
  Set a positive entry or byte limit. Full events cost more network
  bandwidth than lite invalidation but can save the next remote read.
  For example, use ``NearCacheOptions(mode="refresh", high_units=500)``.
  Only updates of resident keys replace the stored frame and restart
  the local TTL. The server expiry is independent. Inserts, deletes,
  priming or transformed events, missing payloads, malformed frames and
  oversized replacements evict the entry. A typed hit decodes the frame
  on the reader. On decode failure the client drops the frame and fetches
  from the server once. A remote decode error reaches the caller.
  A typed null stays out of the cache. With ``encoded=True`` a framed
  null is cacheable. Some proxies omit the payload for a null update.
* ``"invalidate"`` works with JSON or POF on v0 and v1. The client waits
  for an acknowledged all-entry lite subscription before returning the
  cache. An insert, update, deletion or server expiry evicts the key.
  The next read fetches it again. A shared full listener does not change
  this behavior. Set a positive entry or byte limit, even with a local TTL.
* ``"present"`` and ``"auto"`` use the per-key strategy above on either
  protocol with the same limits as ``"invalidate"``.

.. code-block:: python

   from coherence import CacheOptions, NearCacheOptions

   near = NearCacheOptions(mode="invalidate", high_units=1_000, ttl=30_000)
   cache = await session.get_cache("people", CacheOptions(near_cache_options=near))
   person = await cache.get("ada")
   print(cache.near_cache_stats.invalidations)

Refresh and all invalidation modes keep serialized keys and values. A local hit decodes a
fresh value, so changing the result cannot change later reads. Use keys
with a stable serialized identity. A Python set or dictionary can collapse
equal keys such as ``True`` and ``1`` before the client receives them.
Use individual calls to distinguish these keys. Missing and null values
stay out of the typed near cache. In these modes, ``get_or_default`` returns
the default only for a missing mapping.

For encoded POF reads, reserve the front for the original serialized frames
when creating the cache. Use a POF session with refresh or any invalidation mode on v0 or v1.

.. code-block:: python

   near = NearCacheOptions(mode="invalidate", encoded=True, high_units_memory=1_048_576)
   cache = await session.get_cache("accounts", CacheOptions(near_cache_options=near))
   raw = cache.encoded()
   frame = await raw.get("ada")
   print(cache.near_cache_stats.bytes)

All direct encoded reads on this handle share the same entries, listener
and statistics. A hit returns an owned ``PofFrame``. The byte budget includes
the framed key and value. A stored null uses the two-byte frame ``15 64``
and can be cached. A miss returns ``None`` and stays out of the front.
Typed reads go to the server without updating these statistics. Writes
through either API invalidate affected entries. Forwarding an unregistered
value requires a server that can store its bytes without converting them.
The default ``encoded=False`` reserves the front for typed reads.

When requesting the same cache again from a session, reuse the same
configuration, including the default expiry and near-cache options.
Conflicting options raise ``ValueError``.

A truncate notification clears local entries before public lifecycle
callbacks run. On a detected listener gap the client immediately clears
the near cache and waits for the subscription to be acknowledged again.
Reads started during the gap bypass local lookup and storage even if they
resume after recovery. A reply from an older generation may reach its
original caller, but cannot repopulate the near cache. Releasing or
destroying a cache or closing its session discards its local entries.

Concurrent reads for the same key wait for a pending fill and recheck
the local entry. Unrelated keys can load independently. A change to a
key retires its pending fill even when no entry is cached. Missing
values and caller defaults are never cached. Up to 256 keys can have
outstanding fills, including retired requests until they finish. At
capacity, single misses go directly to the server. Bulk reads fetch
missing keys in batches and only cache rows after the corresponding
stream completes successfully.

Local writes and entry processors bypass the affected keys until the
operation finishes. An error or cancellation evicts uncertain entries.
Operations with unbounded targets, such as a filtered processor, clear
the entire front. Refresh and invalidate modes evict the affected keys even on a
failed conditional write. A streaming processor stays fenced until completion,
cancellation or timeout.

The existing statistics object keeps cumulative counters across these
clears. Resident size and bytes drop to zero. Reads that bypass local
lookup do not count as hits or misses. Changes on another client can
precede their notifications, so a local read may temporarily lag the
backing cache. If the client cannot decode a listener key, each
serialized mode clears the front and bypasses it until you release and reacquire
the handle.

A near cache is configured via `NearCacheOptions` which provides several
options for controlling how entries will be cached locally.

    - `ttl` - configures the time-to-live of locally cached entries (this has no
      impact on entries stored within Coherence).  If not specified, or the
      `ttl` is `0`, entries in the near cache will not expire
    - `high_units` - configures the max number of entries that may be locally
       cached.  Once the number of locally cached entries exceeds the configured
       value, the cache will be pruned down (least recently used entries first)
       to a target size based on the configured `prune_factor`
       (defaults to `0.80` meaning the prune operation would retain 80% of
       the entries)
    - `high_units_memory` - limits the sum of resident key and value bytes.
      Refresh and invalidation count the serialized key and value including framing.
      Python object overhead, temporary buffers and pending requests are
      excluded. Update mode estimates the in-memory size of each entry.
      A replacement releases its old allocation before admission. An entry
      larger than the limit stays out without displacing unrelated rows.
    - `prune_factor` - configures the target near cache size after exceeding
       either `high_units` or `high_units_memory` high-water marks

.. note::
  `high_units` and `high_units_memory` are mutually exclusive

Examples of configuring near caching:

.. code-block:: python

  # obtain NamedCache 'person' and configure near caching with a local
  # ttl of 20_000 millis
  near_options: NearCacheOptions = NearCacheOptions(20_000)
  cache_options: CacheOptions = CacheOptions(near_cache_options=near_options)
  cache: NamedCache[int, Person] = await session.get_cache("person", cache_options)


.. code-block:: python

  # obtain NamedCache 'person' and configure near caching with a max
  # number of entries of 1_000 and when pruned, it will be reduced
  # to 20%
  near_options: NearCacheOptions = NearCacheOptions(high_units=1_000, prune_factor=0.20)
  cache_options: CacheOptions = CacheOptions(near_cache_options=near_options)
  cache: NamedCache[int, Person] = await session.get_cache("person", cache_options)

To verify the effectiveness of a near cache, several statistics are monitored
and may be obtained from the `CacheStats` instance returned by the
`near_cache_stats` property of the `NamedMap` or `NamedCache`

The following statistics are available (the statistic name given is the same
property name on the `CacheStats` instance)

    - invalidations - resident entries actually removed by change events,
      local mutations or lifecycle purges. Repeated events for an absent
      key add nothing. Local TTL expiry and pruning have separate counters.
    - bypasses - keys read directly from the server without a local lookup,
      including reads during a listener gap or a pending write. These reads
      count as neither hits nor misses.
    - hits - the number of times an entry was found in the near cache
    - misses - the number of times an entry was not found in the near cache
    - misses_duration - The accumulated time, in millis, spent for a cache miss
      (i.e., having to make a remote call and update the local cache)
    - hit_rate - the ratio of hits to misses
    - puts - the total number of puts that have been made against the near cache
    - gets - the total number of gets that have been made against the near cache
    - prunes - the number of times the cache was pruned due to exceeding the
      configured `high_units` or `high_units_memory` high-water marks
    - expires - the number of times the near cache's expiry logic expired entries
    - num_pruned - the total number of entries that were removed due to exceeding the
      configured `high_units` or `high_units_memory` high-water marks
    - num_expired - the total number of entries that were removed due to
      expiration
    - prunes_duration - the accumulated time, in millis, spent pruning
      the near cache
    - expires_duration - the accumulated time, in millis, removing
      expired entries from the near cache
    - size - the total number of entries currently held by the near cache
    - bytes - current resident bytes measured as described for ``high_units_memory``

.. note::
  The `near_cache_stats` option will return `None` if near caching isn't
  configured or available

The following example demonstrates the value that near caching can provide:

.. literalinclude:: ../examples/near_caching.py
    :language: python
    :linenos:

Using a near cache and a filtered view together
-----------------------------------------------

Use a near cache for repeated key lookups and a :doc:`view <querying>`
for repeated reads of a filtered result. They have separate memory budgets.
A key can occupy both, and evicting it from the near cache leaves the view
intact. Opening a view fails if the complete result exceeds its entry or
byte limit. Close unused views to release their data and registrations.

In the Python interoperability test, 100 sequential reads of an unchanged
score required one remote get with invalidation and 100 without it. This
counts key reads only. Each view also performs an initial server query and
may issue repair queries as scores change. Compare the hit counts and
resident bytes with the cost of those queries for your workload.

For an uncached check, open another session in the same scope and format,
get the same named cache without near-cache options and read through it.
To roll back, move traffic to that handle, close the views, remove your
listeners and release the old handle. Destroying the cache would delete
the shared data. The following example uses the second session to check
the filtered result after each change.

.. literalinclude:: ../examples/views/live_scores.py
    :language: python
    :start-at: import argparse
