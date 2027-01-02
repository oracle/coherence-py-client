# Copyright (c) 2026, 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Locally materialized results of a backing cache query."""

from __future__ import annotations

import asyncio
import math
from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import Context
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from inspect import isawaitable, iscoroutine
from itertools import groupby
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar, cast
from weakref import WeakSet

from . import _pof
from ._local_query import local_filter, local_order
from ._processor_result import processor_decoder
from ._repair import RepairQuery, ViewCapacityError, _row_size, _value_frame, _ViewRow
from ._view_write import Proposal, ViewWriteError, ViewWriteResult, decision, mutation, outcome, returning
from .aggregator import EntryAggregator
from .entry import MapEntry
from .event import MapEvent, MapLifecycleEvent, _InternalListener, _MapEventsManager
from .extractor import ValueExtractor
from .filter import Filter, Filters
from .processor import ConditionalProcessor, EntryProcessor, _PreparedPut, _TimedValue
from .view_changes import ViewChangeKind, ViewSubscription, _Notice

if TYPE_CHECKING:
    from .client import NamedMap

K = TypeVar("K")
V = TypeVar("V")
E = TypeVar("E")


_Row = TypeVar("_Row")
_Match = bool | Awaitable[bool]
_IndexUpdates = dict[bytes, bytes | None | Exception]


class ViewStatus(StrEnum):
    """Availability of a CacheView."""

    STARTING = "starting"
    READY = "ready"
    RECOVERING = "recovering"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class ViewMetrics:
    """Point-in-time counts. Resident sizes cover published data only."""

    status: ViewStatus
    generation: int
    resident_entries: int
    resident_bytes: int
    pending_keys: int
    pending_bytes: int
    queue_high_water: int
    resync_count: int
    last_error: str | None


class _ViewBase(Generic[K, V]):
    """Shared subscription, recovery and atomic publication for read-only views."""

    _keys_only = False
    _extractor: ValueExtractor[V, Any] | None = None
    _project: Callable[[V | None], object] | None = None
    _MAX_ATTEMPTS = 5
    _MAX_ROUNDS = 64

    def __init__(
        self,
        cache: NamedMap[K, V],
        predicate: Filter,
        *,
        max_entries: int,
        max_dirty_keys: int,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> None:
        for limit in (max_entries, max_dirty_keys, max_bytes, max_pending_bytes):
            if type(limit) is not int or limit < 1:
                raise ValueError("View limits must be positive integers")
        for seconds in (recovery_timeout_seconds, verify_interval_seconds):
            if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError("View timeout and interval must be finite nonnegative seconds")
        if not recovery_timeout_seconds:
            raise ValueError("View recovery timeout must be positive")
        self._query = RepairQuery(
            cache,
            predicate,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            reserve_pending=self._reserve,
            keys_only=self._keys_only,
            project=self._project,
            extractor=self._extractor,
        )
        self._max_bytes = max_bytes
        self._max_pending_bytes = max_pending_bytes
        self._recovery_timeout = recovery_timeout_seconds
        self._interval = verify_interval_seconds
        self._source_reads: set[asyncio.Task[Any]] = set()
        self._manager: _MapEventsManager[K, V] = cache._events_manager
        self._remove = self._query.remove_filter
        self._upsert = self._query.upsert_filter
        self._max_entries = max_entries
        self._replacing = False
        self._max_dirty_keys = max_dirty_keys
        self._status = ViewStatus.STARTING
        self._error: Exception | None = None
        self._image: dict[bytes, _ViewRow[K, V]] = {}
        self._subscriptions: WeakSet[ViewSubscription[K, Any]] = WeakSet()
        self._indexes: WeakSet[ViewIndex[K, Any]] = WeakSet()
        self._dirty: dict[bytes, K] = {}
        self._checking: dict[bytes, K] = {}
        self._changed = asyncio.Event()
        self._started = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._operation: asyncio.Task[None] | None = None
        self._generation = 1
        self._stream_generation = -1
        self._accepting = True
        self._resident_bytes = 0
        self._pending_bytes = 0
        self._high_water = 0
        self._resyncs = 0
        self._last_error: str | None = None
        self._verify_at: float | None = None

    async def _start(self) -> Self:
        # A caller's request_timeout covers bootstrap only, never later background work.
        if self._worker is None and self._status == ViewStatus.STARTING:
            self._worker = asyncio.create_task(self._run(self._manager._timeout()), context=Context())
        try:
            await self.wait_ready()
        except BaseException:
            await self.close()
            raise
        return self

    @property
    def status(self) -> ViewStatus:
        """The current availability of the local image."""
        return self._status

    @property
    def ready(self) -> bool:
        """Whether a complete image is currently available."""
        return self._status == ViewStatus.READY

    @property
    def metrics(self) -> ViewMetrics:
        """Return an immutable snapshot, including the lifetime peak of distinct pending keys."""
        return ViewMetrics(
            self._status,
            self._generation,
            len(self._image),
            self._resident_bytes,
            len(self._dirty) + len(self._checking),
            self._pending_bytes,
            self._high_water,
            self._resyncs,
            self._last_error,
        )

    def _require_ready(self) -> None:
        if self._status == ViewStatus.RECOVERING:
            raise ConnectionError("View is recovering")
        if self._error is not None:
            raise self._error.with_traceback(None)
        if self._status != ViewStatus.READY:
            raise RuntimeError(f"View is {self._status}")

    async def _select(
        self,
        snapshot: Callable[[], Awaitable[tuple[_Row, ...]]],
        match: Callable[..., _Match] | None,
        order_by: Callable[..., Any] | None,
        reverse: bool,
    ) -> tuple[_Row, ...]:
        if match is not None and not callable(match):
            raise TypeError("Expected a local selection predicate")
        if order_by is not None and not callable(order_by):
            raise TypeError("Expected a local ordering function")
        if type(reverse) is not bool or (reverse and order_by is None):
            raise ValueError("reverse must be a bool and requires order_by when true")
        generation = self._generation

        def check() -> None:
            self._require_ready()
            if self._generation != generation:
                raise ConnectionError("View generation retired during selection")

        async def evaluate(callback: Callable[..., Any], row: _Row) -> Any:
            if self._keys_only:
                result = callback(row)
            else:
                assert isinstance(row, MapEntry)
                result = callback(row.key, row.value)
            if isawaitable(result):
                result = await result
            check()
            return result

        # Detach the entire image before running caller code. A same-generation
        # repair can proceed while an async predicate is suspended.
        identities = tuple(self._image) if order_by is not None else ()
        rows = await snapshot()
        check()
        if match is None and order_by is None:
            return rows
        selected = []
        ordered: list[tuple[bytes, Any, _Row]] = []
        for index, row in enumerate(rows):
            if match is not None:
                keep = await evaluate(match, row)
                if type(keep) is not bool:
                    raise TypeError("Local selection predicate must return a bool")
                if not keep:
                    continue
            if order_by is None:
                selected.append(row)
            else:
                ordered.append((identities[index], await evaluate(order_by, row), row))
        if order_by is None:
            return tuple(selected)
        # Keep ascending wire-key ties in both directions. Comparisons can run caller code.
        ordered.sort(key=lambda item: item[0])
        ordered.sort(key=lambda item: item[1], reverse=reverse)
        check()
        return tuple(item[2] for item in ordered)

    async def wait_ready(self) -> None:
        """Wait for a complete result after startup or recovery, or raise a terminal failure."""
        if self._worker is None and self._status == ViewStatus.STARTING:
            raise RuntimeError("Create a view with await cache.view(predicate)")
        while self._status in (ViewStatus.STARTING, ViewStatus.RECOVERING):
            await self._started.wait()
        self._require_ready()

    async def contains_key(self, key: K) -> bool:
        """Test membership independently of the value, including a stored None."""
        self._require_ready()
        return self._query._identity(key) in self._image

    async def size(self) -> int:
        """Return the number of entries in the published image."""
        self._require_ready()
        return len(self._image)

    async def __aenter__(self) -> Self:
        return await self._start()

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def _replace(self, other: Callable[..., _Row]) -> _Row:
        self._require_ready()
        if self._replacing:
            raise RuntimeError("View replacement already in progress")
        self._replacing = True
        try:
            replacement: Any = other(
                self._query._cache,
                self._query.source_predicate(),
                max_entries=self._max_entries,
                max_dirty_keys=self._max_dirty_keys,
                max_bytes=self._max_bytes,
                max_pending_bytes=self._max_pending_bytes,
                recovery_timeout_seconds=self._recovery_timeout,
                verify_interval_seconds=self._interval,
            )
            await replacement._start()
            try:
                self._require_ready()
                await self.close()
            except BaseException:
                await replacement.close()
                raise
            return replacement
        finally:
            self._replacing = False

    async def _source_read(self, read: Callable[[], Awaitable[E]]) -> E:
        from . import _TIMEOUT_CONTEXT_VAR

        self._require_ready()
        generation = self._generation
        timeout = _TIMEOUT_CONTEXT_VAR.get(self._query._cache.session.options.request_timeout_seconds)
        deadline = asyncio.get_running_loop().time() + timeout

        async def run() -> E:
            self._check_generation(generation, deadline)
            return await read()

        async with asyncio.timeout_at(deadline):
            task = asyncio.create_task(run())
            self._source_reads.add(task)
            try:
                result = await task
            except asyncio.CancelledError:
                caller = asyncio.current_task()
                if caller is not None and not caller.cancelling():
                    self._require_ready()
                    self._check_generation(generation, deadline)
                raise
            finally:
                self._source_reads.discard(task)
            self._require_ready()
            self._check_generation(generation, deadline)
            return result

    async def get_from_source(self, key: K) -> MapEntry[K, V] | None:
        """Fetch a matching source entry. A mapped null still has a row."""
        rows = await self.get_all_from_source((key,))
        return rows[0] if rows else None

    async def get_all_from_source(self, keys: Iterable[K]) -> tuple[MapEntry[K, V], ...]:
        """Fetch matching entries in first-request order, coalescing serialized identities."""
        if keys is None:
            raise TypeError("Expected an iterable of source keys")
        return await self._source_read(lambda: self._query.source_entries(keys, None))

    async def entries_from_source(self, filter: Filter | None = None) -> tuple[MapEntry[K, V], ...]:
        """Fetch source rows matching the frozen predicate and any additional filter."""
        return await self._source_read(lambda: self._query.source_entries(None, filter))

    async def aggregate_from_source(
        self, aggregator: EntryAggregator[E], *, keys: Iterable[K] | None = None, filter: Filter | None = None
    ) -> E | None:
        """Perform one remote reduction of original values within the frozen predicate."""

        async def reduce() -> E | None:
            scope = await self._query.source_scope(keys, filter)
            return await self._query._cache.aggregate(aggregator, filter=scope)

        return await self._source_read(reduce)

    def _withdraw(self) -> None:
        for task in self._source_reads:
            task.cancel()
        for index in tuple(self._indexes):
            if self._status == ViewStatus.RECOVERING:
                index._retire(ConnectionError("View index generation retired"))
            else:
                index._retire(self._error or RuntimeError("View is closed"))
        self._accepting = False
        self._image = {}
        self._resident_bytes = 0
        self._checking.clear()
        self._dirty.clear()
        self._pending_bytes = 0

    def _stop(self, error: Exception | None) -> None:
        if self._status in (ViewStatus.FAILED, ViewStatus.CLOSED):
            return
        self._status = ViewStatus.FAILED if error else ViewStatus.CLOSED
        self._error = error.with_traceback(None) if error is not None else None
        if error is not None:
            self._last_error = str(error) or type(error).__name__
        self._withdraw()
        for subscription in tuple(self._subscriptions):
            subscription._finish(error)
        self._started.set()
        if self._worker is not None and self._worker is not asyncio.current_task():
            self._worker.cancel()

    async def close(self) -> None:
        """Detach this view and leave the source cache and other listeners open."""
        self._stop(None)
        if self._worker is not None:
            # Cancelling a closer must not interrupt the worker's unsubscribe requests.
            await asyncio.wait([self._worker])
            if not self._worker.cancelled():
                self._worker.result()
        self._status = ViewStatus.CLOSED
        self._error = None

    def _retire(self, error: Exception | None) -> None:
        """Fence pending results before any other task can observe the gap."""
        if self._status == ViewStatus.STARTING:
            self._stop(error)
            return
        if self._status in (ViewStatus.CLOSED, ViewStatus.FAILED):
            return
        if error is not None:
            self._last_error = str(error) or type(error).__name__
        if not self._accepting:
            return  # Already waiting for the shared listener manager to restore all routes.
        if self.ready:
            for subscription in tuple(self._subscriptions):
                subscription._reset()
        self._generation += 1
        self._status = ViewStatus.RECOVERING
        self._started.clear()
        self._withdraw()
        self._changed.set()
        if self._operation is not None and self._operation is not asyncio.current_task():
            self._operation.cancel()

    def _gap(self) -> None:
        if self._manager._closed:
            self._stop(None)
        else:
            self._retire(ConnectionError("View subscription interrupted"))

    def _truncate(self, name: str) -> None:
        self._retire(ConnectionError("Source cache truncated"))

    def _reserve(self, size: int) -> None:
        if self._pending_bytes + size > self._max_pending_bytes:
            raise BufferError("Pending view byte limit exceeded")
        self._pending_bytes += size

    def _mark(self, event: MapEvent[K, V]) -> None:
        # A delayed update or lite delete cannot prove current membership. Record only
        # the key on the reader. The worker rechecks it using the original predicate.
        if not self._accepting:
            return
        try:
            key, identity = self._query.event_key(event._key_bytes)
            if identity in self._dirty:
                return
            if identity in self._checking:
                del self._checking[identity]  # Supersede this answer, retaining its key reservation.
            else:
                if len(self._dirty) + len(self._checking) >= self._max_dirty_keys:
                    raise BufferError("Dirty key limit exceeded")
                self._reserve(len(identity))
            self._dirty[identity] = key
            self._high_water = max(self._high_water, len(self._dirty) + len(self._checking))
            self._changed.set()
        except BufferError as error:
            self._retire(error)
        except Exception as error:
            self._stop(error)

    def _check_generation(self, generation: int, deadline: float) -> None:
        if generation != self._generation or self._manager._generation != self._stream_generation:
            raise ConnectionError("View generation retired")
        if not self._accepting or self._manager._closed:
            raise asyncio.CancelledError
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("View synchronization timed out")

    def _subscribe(self, subscription: ViewSubscription[K, Any]) -> None:
        if self._status != ViewStatus.RECOVERING:
            self._require_ready()
        self._subscriptions.add(subscription)
        if self.ready:
            subscription._replay()

    def _notices(self, matches: dict[bytes, _ViewRow[K, V]]) -> list[_Notice]:
        changes = []
        for key in self._checking:
            before, after = key in self._image, key in matches
            old = _value_frame(self._image.get(key))
            new = _value_frame(matches.get(key))
            if before == after and old == new:
                continue
            kind = ViewChangeKind.UPDATE
            if not before:
                kind = ViewChangeKind.INSERT
            elif not after:
                kind = ViewChangeKind.DELETE
            changes.append(_Notice(kind, self._generation, key, old, new))
        return changes

    def _prepare_indexes(
        self, matches: dict[bytes, _ViewRow[K, V]], generation: int, deadline: float
    ) -> dict[ViewIndex[K, Any], _IndexUpdates]:
        # Keep the old image and every index readable while calling extractors.
        # A callback can retire this generation or attach another index.
        staged: dict[ViewIndex[K, Any], _IndexUpdates] = {}
        if self.ready and any(i._extract is not None for i in self._indexes):
            changes = self._notices(matches)
            while pending := [i for i in self._indexes if i._extract is not None and i not in staged]:
                for index in pending:
                    if not index.closed:
                        staged[index] = index._prepare(changes)
                        self._check_generation(generation, deadline)
        return staged

    def _notify(self, changes: list[_Notice], staged: dict[ViewIndex[K, Any], _IndexUpdates]) -> None:
        for index in tuple(self._indexes):
            index._commit(changes, staged.get(index))
        # Predicates may reenter. The entire image and all indexes must agree first.
        for subscription in tuple(self._subscriptions):
            for notice in changes:
                subscription._offer(notice)

    def _apply_batch(
        self,
        image: dict[bytes, _ViewRow[K, V]],
        size: int,
        matches: dict[bytes, _ViewRow[K, V]],
        staged: dict[ViewIndex[K, Any], _IndexUpdates],
    ) -> int:
        # _mark removed keys changed during any chunk. Count only the clean answers,
        # including removals, before publishing anything. Never copy the full live image.
        count = len(image)
        for identity in self._checking:
            if identity in image:
                count -= 1
                size -= _row_size(identity, image[identity])
            if identity in matches:
                count += 1
                size += _row_size(identity, matches[identity])
        if count > self._max_entries:
            raise ViewCapacityError("View entry limit exceeded")
        if size > self._max_bytes:
            raise ViewCapacityError("View byte limit exceeded")

        # No await between validation and publication. During a reload this image is private.
        changes = self._notices(matches) if self.ready and (self._subscriptions or self._indexes) else []
        for identity in self._checking:
            if identity in matches:
                image[identity] = matches[identity]
            else:
                image.pop(identity, None)
        self._checking.clear()
        self._pending_bytes = sum(map(len, self._dirty))
        if self.ready:
            self._resident_bytes = size
            if changes:
                self._notify(changes, staged)
        return size

    async def _reconcile(self, image: dict[bytes, _ViewRow[K, V]], size: int, generation: int, deadline: float) -> int:
        rounds = 0
        while self._dirty:
            rounds += 1
            if rounds > self._MAX_ROUNDS:
                raise BufferError("View overloaded by sustained changes")
            self._checking, self._dirty = self._dirty, {}
            matches: dict[bytes, _ViewRow[K, V]] = {}
            for batch in self._query.batches(self._checking.values()):
                matches.update(await self._query.read(batch))
                self._check_generation(generation, deadline)
            staged = self._prepare_indexes(matches, generation, deadline)
            size = self._apply_batch(image, size, matches, staged)
            staged.clear()
            matches.clear()
            self._check_generation(generation, deadline)
        self._changed.clear()
        return size

    async def _refresh(self, full: bool, deadline: float) -> None:
        generation = self._generation
        if full:
            # The cache manager restores the shared routes and waits for both acknowledgements.
            # A full-to-lite downgrade replaces a live route without dropping the stream.
            # Wait for its acknowledgement (or rollback) before reading the new image.
            if self._manager._lite_gap:
                async with self._manager._changes:
                    pass
            await self._manager._wait_ready()
            self._stream_generation = self._manager._generation
            self._accepting = True
            updated = await self._query.read()
            self._check_generation(generation, deadline)
            size = sum(_row_size(k, entry) for k, entry in updated.items())
        else:
            updated = self._image
            size = self._resident_bytes
        size = await self._reconcile(updated, size, generation, deadline)
        self._check_generation(generation, deadline)
        self._image, self._resident_bytes = updated, size
        if full:
            recovering = self._status == ViewStatus.RECOVERING
            self._status = ViewStatus.READY
            for subscription in tuple(self._subscriptions):
                subscription._replay()
                self._check_generation(generation, deadline)
            if recovering:
                self._resyncs += 1
            self._verify_at = asyncio.get_running_loop().time() + self._interval if self._interval else None
            self._started.set()

    async def _attempt(self, full: bool, deadline: float) -> None:
        # Interrupt just the read on a reset. Closing the view cancels the owning worker too.
        self._operation = asyncio.create_task(self._refresh(full, deadline))
        try:
            await self._operation
        except asyncio.CancelledError:
            if self._worker is None or self._worker.cancelling():
                raise
            if self._accepting:
                self._retire(ConnectionError("View query cancelled"))
        except ViewCapacityError:
            raise
        except Exception as error:
            self._retire(error)
        finally:
            self._operation = None

    async def _recover(self) -> None:
        deadline = asyncio.get_running_loop().time() + self._recovery_timeout
        async with asyncio.timeout_at(deadline):
            for attempt in range(self._MAX_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(0.1 * 2 ** (attempt - 1))
                completed = self._resyncs
                await self._attempt(True, deadline)
                # A newly admitted write can fail as soon as wait_ready()
                # wakes, before this worker resumes. A published generation
                # ends this recovery even if the next one is already pending.
                if self._resyncs != completed or self._status != ViewStatus.RECOVERING:
                    return
        raise ConnectionError(f"View recovery exhausted: {self._last_error}")

    async def _maintain(self) -> None:
        loop = asyncio.get_running_loop()
        while self._status in (ViewStatus.READY, ViewStatus.RECOVERING):
            if self._status == ViewStatus.RECOVERING:
                await self._recover()
                continue
            if self._verify_at is not None and loop.time() >= self._verify_at:
                self._retire(None)
                continue
            try:
                async with asyncio.timeout_at(self._verify_at):
                    await self._changed.wait()
            except TimeoutError:
                self._retire(None)
                continue
            if self.ready:
                deadline = loop.time() + self._manager._timeout()
                try:
                    async with asyncio.timeout_at(deadline):
                        await self._attempt(False, deadline)
                except TimeoutError:
                    self._retire(TimeoutError("Live view repair timed out"))

    async def _run(self, timeout: float) -> None:
        manager = self._manager
        listener = _InternalListener[K, V]()
        listener.on_any(self._mark)
        listener._on_lite_gap = self._gap
        remove, upsert = self._remove, self._upsert
        truncated = MapLifecycleEvent.TRUNCATED.value
        try:
            deadline = asyncio.get_running_loop().time() + timeout
            async with asyncio.timeout_at(deadline):
                await manager._wait_ready()
                manager._gap_handlers.add(self._gap)
                manager._emitter.on(truncated, self._truncate)
                await manager._register_filter_listener(listener, remove, lite=True)
                await manager._register_filter_listener(listener, upsert, lite=self._keys_only)
                await self._refresh(True, deadline)
            await self._maintain()
        except asyncio.CancelledError:
            self._stop(ConnectionError("View worker cancelled"))
            raise
        except Exception as error:
            self._stop(error)
        finally:
            manager._gap_handlers.discard(self._gap)
            manager._emitter.off(truncated, self._truncate)
            self._checking.clear()
            self._dirty.clear()
            try:
                await manager._discard_listener(listener, upsert)
            finally:
                await manager._discard_listener(listener, remove)


class _ValueView(_ViewBase[K, V], Generic[K, V, E]):
    """Reads shared by full, projected and extracted images."""

    def _entries_for(self, identities: Iterable[bytes]) -> tuple[MapEntry[K, E | None], ...]:
        self._require_ready()
        generation = self._generation
        rows = [(k, self._image[k]) for k in identities if k in self._image]
        result: list[MapEntry[K, E | None]] = []
        for k, row in rows:
            if isinstance(row, MapEntry):
                # Full views retain MapEntry[K, V] and expose V as their result type.
                result.append(deepcopy(cast(MapEntry[K, E | None], row)))
            else:
                key = self._query.event_key(k)[0]
                result.append(MapEntry(key, None if row is None else self._query._serializer.deserialize(row)))
        self._require_ready()
        if generation != self._generation:
            raise ConnectionError("View generation retired during local lookup")
        return tuple(result)

    async def lookup(self, key: K) -> MapEntry[K, E | None] | None:
        """Return a detached local entry, including a mapped null, or None on absence."""
        rows = await self.get_all((key,))
        return rows[0] if rows else None

    async def get_all(self, keys: Iterable[K]) -> tuple[MapEntry[K, E | None], ...]:
        """Read one committed image in first serialized-key order. Misses are omitted."""
        self._require_ready()
        generation = self._generation
        identities = dict.fromkeys(self._query._identity(k) for k in keys)
        if generation != self._generation:
            raise ConnectionError("View generation retired during key selection")
        return self._entries_for(identities)

    async def select_local(
        self,
        predicate: Filter | None = None,
        *,
        order_by: ValueExtractor[Any, Any] | None = None,
        reverse: bool = False,
    ) -> tuple[MapEntry[K, E | None], ...]:
        """Apply supported filters and Java scalar ordering locally to detached rows."""

        async def rows() -> tuple[MapEntry[K, E | None], ...]:
            return self._entries_for(self._image)

        match = local_filter(predicate) if predicate is not None else None
        order = local_order(order_by) if order_by is not None else None
        return await self._select(rows, match, order, reverse)

    async def select_indexed(self, first: ViewRange[K], *others: ViewRange[K]) -> tuple[MapEntry[K, E | None], ...]:
        """Intersect local ranges from this generation, retaining the first range's order."""
        ranges = (first, *others)
        for bound in ranges:
            if not isinstance(bound, ViewRange) or bound.index._active() is not self:
                raise ValueError("Expected a range from an index on this view")
        ordered = first._identities()
        selected = set(ordered)
        for other in others:
            selected.intersection_update(other._identities())
        rows = self._entries_for(k for k in ordered if k in selected)
        for bound in ranges:
            bound.index._active()
        return rows


class CacheView(_ValueView[K, V, V]):
    """A read-only, eventually consistent result created with :meth:`NamedMap.view`.

    Reads use the last published image while changes are rechecked on the server.
    Detected gaps, truncation and pending work overflow suspend reads until a fresh
    result is available. Capacity or exhausted recovery failures are terminal.
    """

    async def to_keys(self) -> KeyView[K, V]:
        """Open a fresh read-only key image and close this view once the new one is ready."""
        return await self._replace(KeyView)

    async def index(self, *, max_bytes: int | None = None, java_strings: bool = False) -> ViewIndex[K, V]:
        """Index the exact stored values of this generation locally."""
        return ViewIndex(self, java_strings=java_strings, max_bytes=max_bytes)

    async def index_by(
        self, extract: Callable[[V | None], E], *, max_bytes: int | None = None, java_strings: bool = False
    ) -> ViewIndex[K, E]:
        """Index a synchronous extraction from each detached local value, including None.

        Each call creates an independent index. An extractor failure or overflow
        retires only that index. Rebuild explicitly after a generation change.
        """
        if not callable(extract):
            raise TypeError("Expected a local index extractor")
        return ViewIndex(self, java_strings=java_strings, max_bytes=max_bytes, extract=extract)

    def changes(
        self,
        *,
        key: K | None = None,
        match: Callable[[K, V | None], bool] | None = None,
        staging_pending: int | None = None,
        staging_bytes: int | None = None,
        max_pending: int | None = None,
        max_bytes: int | None = None,
    ) -> ViewSubscription[K, V]:
        """Emit replay inserts and synchronization, followed by committed value and membership changes.

        Select one key or use a synchronous match predicate before charging the queue.
        The queue defaults to the entry limit plus two markers and the view byte limit.
        """
        return ViewSubscription(
            self,
            max_pending,
            max_bytes,
            key=key,
            match=match,
            staging_pending=staging_pending,
            staging_bytes=staging_bytes,
        )

    async def get(self, key: K) -> V | None:
        """Return a copy of the local value, or None if the key is absent."""
        self._require_ready()
        entry = self._image.get(self._query._identity(key))
        return deepcopy(entry.value) if isinstance(entry, MapEntry) else None

    async def select(
        self,
        match: Callable[[K, V | None], _Match] | None = None,
        *,
        order_by: Callable[[K, V | None], Any] | None = None,
        reverse: bool = False,
    ) -> tuple[MapEntry[K, V], ...]:
        """Filter a detached local snapshot by key and value. Omit match to return all rows."""
        return await self._select(self.snapshot, match, order_by, reverse)

    async def snapshot(self) -> tuple[MapEntry[K, V], ...]:
        """Copy the entries, preserving distinct wire keys even when Python considers them equal."""
        self._require_ready()
        return deepcopy(tuple(entry for entry in self._image.values() if isinstance(entry, MapEntry)))


class _GuardedView(CacheView[K, V]):
    """Atomic entry operations on a full view. Local reads remain asynchronous."""

    _proposal: Proposal | None = None
    _existing_only = False

    def __init__(self, cache: NamedMap[K, V], predicate: Filter, **options: Any) -> None:
        super().__init__(cache, predicate, **options)
        self._blocked = asyncio.Event()

    @property
    def read_only(self) -> bool:
        """Whether this writer has permanently stopped admitting new writes."""
        return self._blocked.is_set()

    def make_read_only(self) -> None:
        """Stop new writes through this view. Already admitted requests may complete."""
        self._blocked.set()

    def _writable(self) -> None:
        self._require_ready()
        if self.read_only:
            raise PermissionError("View is permanently read-only")

    def _expiry(self, ttl: int | None, *, prior: bool = False) -> int:
        expiry = getattr(self._query._cache, "_default_expiry", 0) if ttl is None else ttl
        if type(expiry) is not int or not -1 <= expiry <= 2**31 - 1:
            raise ValueError("Expected expiry in whole milliseconds from -1 to 2147483647")
        if expiry and (prior or self._proposal is None or self._proposal.has_guard):
            raise ValueError("A guarded view processor cannot set expiry. Specify ttl=0 for processor defaults")
        return expiry

    def _put_guard(self, value: V | None) -> Filter:
        if self._proposal is not None:
            self._query.source_predicate()
            if not self._proposal.record:
                self._proposal.validate(value)
            return self._proposal.guard
        if self._existing_only:
            return Filters.present().And(self._query.source_predicate())
        return self._query.write_guard()

    def _lost_write(self, generation: int, error: BaseException) -> None:
        if self._generation == generation:
            self._retire(error if isinstance(error, Exception) else ConnectionError("View write cancelled"))

    def _prepare(
        self, frame: bytes, value: V | None, *, timed: bool, prior: bool = False
    ) -> _PreparedPut | _TimedValue:
        guard = self._put_guard(value)
        codec = self._query._serializer
        if timed:
            assert self._proposal is not None
            data = codec.serialize(value)
            self._proposal.validate_packet(data, step=None)
            return _TimedValue(frame, data)
        action = mutation(guard, value, record=self._proposal is not None and self._proposal.record)
        if prior:
            action = returning(self._member(), action)
        payload = codec.serialize_control(action)
        if self._proposal is not None and self._proposal.record:
            self._proposal.validate_packet(payload, step=-1)
        return _PreparedPut(frame, payload, processor_decoder(action, codec))

    def _member(self) -> Filter:
        return Filters.present().And(self._query.source_predicate())

    async def put(self, key: K, value: V | None, *, ttl: int | None = None) -> bool:
        """Apply this policy at the entry. Only pure proposals support nonzero expiry."""
        self._writable()
        expiry = self._expiry(ttl)
        if expiry or (self._proposal is not None and self._proposal.record):
            owned, frame = self._target(key)
            prepared = self._prepare(frame, value, timed=bool(expiry))
            self._writable()
            return await self._write(owned, prepared, expiry)
        return await self._write(key, mutation(self._put_guard(value), value))

    async def remove(self, key: K) -> bool:
        """Remove only a present entry currently matching the full predicate."""
        self._writable()
        return await self._write(key, mutation(self._member(), remove=True))

    async def put_returning(self, key: K, value: V | None, *, ttl: int | None = None) -> ViewWriteResult[V]:
        """Return the decision and prior in-view mapping in one entry operation."""
        self._writable()
        self._expiry(ttl, prior=True)
        owned, frame = self._target(key)
        action = self._prepare(frame, value, timed=False, prior=True)
        assert isinstance(action, _PreparedPut)
        return await self._prior(owned, action, self._existing_only)

    async def remove_returning(self, key: K) -> ViewWriteResult[V]:
        """Remove a member and return its previous mapping, including a mapped null."""
        self._writable()
        member = self._member()
        return await self._prior(key, returning(member, mutation(member, remove=True)), True)

    async def _prior(self, key: K, action: EntryProcessor[Any], existing_only: bool) -> ViewWriteResult[V]:
        return await self._submit(key, action, 0, lambda row: outcome(row, existing_only=existing_only))

    async def _write(self, key: K, processor: EntryProcessor[Any] | _TimedValue, expiry: int = 0) -> bool:
        return await self._submit(
            key, processor, expiry, lambda row: True if isinstance(processor, _TimedValue) else decision(row)
        )

    async def _submit(
        self, key: K, action: EntryProcessor[Any] | _TimedValue, expiry: int, decode: Callable[[Any], E]
    ) -> E:
        generation = self._generation
        started = False

        def admit() -> None:
            nonlocal started
            self._admit(generation)
            started = True

        try:
            result = await self._query._cache._view_write(key, action, expiry, admit)
            return decode(result)
        except (Exception, asyncio.CancelledError) as error:
            if started:
                self._lost_write(generation, error)
            raise

    def _target(self, key: K) -> tuple[K, bytes]:
        (frame,) = self._query._serializer.serialize_keys((key,))
        owned, _ = self._query.event_key(frame)
        return owned, frame

    def _write_timeout(self) -> float:
        from . import _TIMEOUT_CONTEXT_VAR

        return _TIMEOUT_CONTEXT_VAR.get(self._query._cache.session.options.request_timeout_seconds)

    def _admit(self, generation: int, deadline: float = math.inf) -> None:
        self._writable()
        self._check_generation(generation, deadline)

    async def put_all(
        self, entries: Mapping[K, V | None] | Iterable[tuple[K, V | None]], *, ttl: int | None = None
    ) -> tuple[bool, ...]:
        """Validate the batch, then invoke one guarded put per key in order.

        A ViewWriteError carries confirmed decisions up to the failed call.
        Earlier writes can survive an error. Never retry a batch blindly.
        """
        self._writable()
        generation = self._generation
        deadline = asyncio.get_running_loop().time() + self._write_timeout()
        expiry = self._expiry(ttl)
        pending: list[tuple[K, _PreparedPut | _TimedValue]] = []
        pairs: list[tuple[K, V | None]] = []
        decisions: list[bool] = []
        started = False
        try:
            async with asyncio.timeout_at(deadline):
                # An application writer can change the supplied mapping or a
                # later key. Own the pairs, then bind all keys before values.
                for k, v in entries.items() if isinstance(entries, Mapping) else entries:
                    if len(pairs) >= self._max_entries:
                        raise ViewCapacityError("View write batch capacity exceeded")
                    pairs.append((k, v))
                    if len(pairs) % 64 == 0:
                        await asyncio.sleep(0)
                targets, remaining = await self._targets(k for k, _ in pairs)
                for (frame, key), (_, value) in zip(targets.items(), pairs, strict=True):
                    packet = self._prepare(frame, value, timed=bool(expiry))
                    payload = packet.frame if isinstance(packet, _TimedValue) else packet.agent
                    remaining -= len(payload)
                    if remaining < 0:
                        raise ViewCapacityError("View write batch capacity exceeded")
                    pending.append((key, packet))
                    if len(pending) % 64 == 0:
                        await asyncio.sleep(0)
                self._writable()
                for key, prepared in pending:
                    self._admit(generation, deadline)
                    started = True
                    decisions.append(await self._write(key, prepared, expiry))
        except Exception as error:
            if not started:
                raise
            raise ViewWriteError(decisions=tuple(decisions)) from error
        return tuple(decisions)

    async def clear(self, *, keys: Iterable[K] | None = None, filter: Filter | None = None) -> tuple[K, ...]:
        """Remove current matches individually. Return only keys confirmed removed."""
        rows = await self._process(None, keys, filter)
        return tuple(row.key for row in rows if row.value is True)

    async def _targets(self, keys: Iterable[K]) -> tuple[dict[bytes, K], int]:
        selected: dict[bytes, K] = {}
        remaining = self._max_bytes
        for k in keys:
            key, frame = self._target(k)
            if frame in selected:
                raise ValueError("Duplicate view write target")
            remaining -= len(frame)
            if remaining < 0 or len(selected) >= self._max_entries:
                raise ViewCapacityError("View write batch capacity exceeded")
            selected[frame] = key
            if len(selected) % 64 == 0:
                await asyncio.sleep(0)
        return selected, remaining

    async def _process(
        self, processor: EntryProcessor[Any] | None, keys: Iterable[K] | None, extra: Filter | None
    ) -> tuple[MapEntry[K, Any], ...]:
        self._writable()
        if keys is not None and extra is not None:
            raise ValueError("Specify keys or a filter, not both")
        generation = self._generation
        deadline = asyncio.get_running_loop().time() + self._write_timeout()
        results: list[MapEntry[K, Any]] = []
        started = False

        def admit() -> None:
            nonlocal started
            self._admit(generation, deadline)
            started = True

        try:
            async with asyncio.timeout_at(deadline):
                scope = self._query.source_predicate(extra)
                guard = Filters.present().And(scope)
                action = mutation(guard, remove=True) if processor is None else ConditionalProcessor(guard, processor)
                self._query._serializer.serialize_control(action)
                requested: dict[bytes, K] | None = None
                targets = None
                if keys is not None:
                    requested, _ = await self._targets(keys)
                    targets = tuple(requested.values())
                    if not targets:
                        return ()

                self._admit(generation, deadline)
                # The outer filter limits candidate entries. The processor
                # rechecks presence and the full scope while holding the entry.
                stream = await self._query._cache._view_invoke_all(
                    action, targets, scope if targets is None else None, admit
                )
                seen: set[bytes] = set()
                try:
                    async for row in stream:
                        if results and len(results) % 64 == 0:
                            await asyncio.sleep(0)
                        identity = self._query._checked_identity(row.key, row._key_bytes)
                        if identity in seen or (requested is not None and identity not in requested):
                            raise ValueError("Unexpected or duplicate view processor key")
                        seen.add(identity)
                        if processor is None:
                            row = MapEntry(row.key, decision(row.value))
                        results.append(row)
                finally:
                    close = getattr(stream, "aclose", None)
                    if close is not None:
                        await close()
        except (Exception, asyncio.CancelledError) as error:
            if not started:
                raise
            self._lost_write(generation, error)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ViewWriteError(results=tuple(results)) from error
        return tuple(results)


class WritableView(_GuardedView[K, V]):
    """A key-guarded or current-entry-guarded full view.

    A failed invocation can commit before its reply is lost. The view
    reconciles the local image without replaying the operation.
    """

    def __init__(self, cache: NamedMap[K, V], predicate: Filter, *, _existing_only: bool = False, **options: Any):
        super().__init__(cache, predicate, **options)
        self._existing_only = _existing_only
        if not _existing_only:
            self._query.write_guard()

    async def invoke(self, key: K, processor: EntryProcessor[E]) -> E | None:
        """Run on one present matching entry. A null result cannot confirm a change."""
        self._writable()
        guard = self._member()
        if not isinstance(processor, EntryProcessor):
            raise TypeError("Expected an entry processor")
        action: EntryProcessor[E] = ConditionalProcessor(guard, processor)
        return await self._submit(key, action, 0, lambda row: cast(E | None, row))

    async def invoke_all(
        self, processor: EntryProcessor[E], *, keys: Iterable[K] | None = None, filter: Filter | None = None
    ) -> tuple[MapEntry[K, E], ...]:
        """Process present matches under an optional additional filter or key restriction.

        Only reported rows are returned. A ViewWriteError retains earlier rows.
        """
        if not isinstance(processor, EntryProcessor):
            raise TypeError("Expected an entry processor")
        return await self._process(processor, keys, filter)


class ProposedView(_GuardedView[K, V]):
    """Validate a proposed scalar independently of the old value and guard its key on storage."""

    def __init__(self, cache: NamedMap[K, V], predicate: Filter, *, _record: bool = False, **options: Any):
        super().__init__(cache, predicate, **options)
        self._proposal = Proposal(
            self._query.source_predicate(), pof=self._query._serializer.format == "pof", record=_record
        )


class KeyView(_ViewBase[K, V]):
    """A read-only set of matching keys created by :meth:`NamedMap.key_view`."""

    _keys_only = True

    async def to_values(self) -> CacheView[K, V]:
        """Replace this key view with a freshly synchronized read-only full view."""
        return await self._replace(CacheView)

    def changes(
        self,
        *,
        key: K | None = None,
        match: Callable[[K], bool] | None = None,
        staging_pending: int | None = None,
        staging_bytes: int | None = None,
        max_pending: int | None = None,
        max_bytes: int | None = None,
    ) -> ViewSubscription[K, None]:
        """Follow membership only. Inserts and deletes carry a key and omit both values.

        Select one key or use a synchronous match predicate before charging the queue.
        The queue defaults to the entry limit plus two markers and the view byte limit.
        """
        return ViewSubscription(
            self,
            max_pending,
            max_bytes,
            key=key,
            match=match,
            staging_pending=staging_pending,
            staging_bytes=staging_bytes,
        )

    async def select(
        self,
        match: Callable[[K], _Match] | None = None,
        *,
        order_by: Callable[[K], Any] | None = None,
        reverse: bool = False,
    ) -> tuple[K, ...]:
        """Filter a detached local snapshot by key without fetching values."""
        return await self._select(self.snapshot, match, order_by, reverse)

    async def snapshot(self) -> tuple[K, ...]:
        """Decode a detached tuple, preserving keys that compare equal in Python."""
        self._require_ready()
        return tuple(self._query.event_key(frame)[0] for frame in self._image)


class ProjectedView(_ValueView[K, V, E]):
    """A read-only result of :meth:`NamedMap.projected_view` or :meth:`NamedMap.extracted_view`.

    The source predicate determines membership. Only the key and the
    projection are retained for each match, even when the projection is None.
    """

    def __init__(
        self,
        cache: NamedMap[K, V],
        predicate: Filter,
        project: Callable[[V | None], E | Awaitable[E]] | None,
        *,
        _extractor: ValueExtractor[V, E] | None = None,
        **options: Any,
    ) -> None:
        self._extractor = _extractor
        if _extractor is None and not callable(project):
            raise TypeError("A projected view requires a callable")
        self._project = project
        super().__init__(cache, predicate, **options)

    def _decode(self, row: _ViewRow[K, V]) -> E | None:
        if row is None:
            return None
        assert isinstance(row, bytes)
        return self._query._serializer.deserialize(row)

    async def index(self, *, max_bytes: int | None = None, java_strings: bool = False) -> ViewIndex[K, E]:
        """Build a local index over the current projected image.

        The separate byte budget defaults to the view's resident limit.
        Create a new index after recovery. No server index is created.
        """
        return ViewIndex(self, java_strings=java_strings, max_bytes=max_bytes)

    def changes(
        self,
        *,
        key: K | None = None,
        match: Callable[[K, E | None], bool] | None = None,
        staging_pending: int | None = None,
        staging_bytes: int | None = None,
        max_pending: int | None = None,
        max_bytes: int | None = None,
    ) -> ViewSubscription[K, E]:
        """Follow the projected results. Unchanged projections produce no update.

        Select one key or use a synchronous match predicate before charging the queue.
        The queue defaults to the entry limit plus two markers and the view byte limit.
        """
        return ViewSubscription(
            self,
            max_pending,
            max_bytes,
            key=key,
            match=match,
            staging_pending=staging_pending,
            staging_bytes=staging_bytes,
        )

    async def get(self, key: K) -> E | None:
        """Decode a local projection. Use contains_key to distinguish absence from None."""
        self._require_ready()
        return self._decode(self._image.get(self._query._identity(key)))

    async def select(
        self,
        match: Callable[[K, E | None], _Match] | None = None,
        *,
        order_by: Callable[[K, E | None], Any] | None = None,
        reverse: bool = False,
    ) -> tuple[MapEntry[K, E | None], ...]:
        """Filter detached local entries by key and projected result, including null."""
        return await self._select(self.snapshot, match, order_by, reverse)

    async def snapshot(self) -> tuple[MapEntry[K, E | None], ...]:
        """Decode detached keys and results, preserving distinct wire identities."""
        self._require_ready()
        return tuple(MapEntry(self._query.event_key(k)[0], self._decode(row)) for k, row in self._image.items())


@dataclass(frozen=True, slots=True)
class ViewRange(Generic[K]):
    """Bounds on one local index for use with select_indexed."""

    index: ViewIndex[K, Any]
    lower: Any = None
    upper: Any = None
    include_lower: bool = True
    include_upper: bool = True

    def _identities(self) -> tuple[bytes, ...]:
        return self.index._range(self.lower, self.upper, self.include_lower, self.include_upper)


_Rank = tuple[int, int | float | str | bytes]


def _rank(value: Any, java_strings: bool = False) -> _Rank:
    """Order numbers at their actual precision. Distinct frames can have equal ranks."""
    if java_strings:
        if type(value) is not str:
            raise TypeError("Java string ordering requires string projections")
        return (2, value.encode("utf-16-be"))
    if type(value) in (_pof.Octet, _pof.Int16, _pof.Int32, _pof.Int64, _pof.BigInteger, _pof.Float32, _pof.Float64):
        value = value.value
    if type(value) is str:
        return (2, value)
    if type(value) in (int, float):
        if type(value) is float and math.isnan(value):
            return (0, 0)
        return (1, value)
    raise TypeError("Ordered lookup requires string or numeric projections")


class ViewIndex(Generic[K, E]):
    """A local index over source values, projections or an extracted property.

    Each row counts its serialized key and indexed result against this
    index's budget. Overflow or withdrawal of its generation retires it.
    """

    def __init__(
        self,
        view: CacheView[K, Any] | ProjectedView[K, Any, E],
        *,
        max_bytes: int | None = None,
        extract: Callable[[Any], E] | None = None,
        java_strings: bool = False,
    ) -> None:
        if not isinstance(view, (CacheView, ProjectedView)):
            raise TypeError("A local index requires a value view")
        if extract is not None and (not isinstance(view, CacheView) or not callable(extract)):
            raise TypeError("A local extractor requires a full value view and a callable")
        self._limit = view._max_bytes if max_bytes is None else max_bytes
        if type(self._limit) is not int or self._limit < 1:
            raise ValueError("View index byte limit must be a positive integer")
        view._require_ready()
        self._generation = view._generation
        self._view: _ViewBase[K, Any] | None = view
        self._error: Exception | None = None
        self._buckets: dict[bytes | None, set[bytes]] = {}
        self._order: tuple[tuple[bytes, ...], ...] | None = None
        self._size = 0
        if type(java_strings) is not bool:
            raise TypeError("java_strings must be a bool")
        self._java_strings = java_strings
        self._extract = extract
        # Only extracted properties need their own reverse mapping. Full
        # values and projected results already have old frames in the image.
        self._values: dict[bytes, bytes | None] = {}
        self._null = (
            view._query._serializer.serialize(None) if isinstance(view, CacheView) and extract is None else None
        )
        for key, row in view._image.items():
            frame = _value_frame(row)
            self._insert(key, self._property(frame) if extract is not None else frame)
            if self._size > self._limit:
                raise ViewCapacityError("View index byte limit exceeded")
        view._require_ready()
        view._indexes.add(self)

    @property
    def generation(self) -> int:
        """Generation this index was built for."""
        return self._generation

    @property
    def closed(self) -> bool:
        """Whether the index was closed, exceeded its limit or lost its generation."""
        return self._view is None

    @property
    def resident_bytes(self) -> int:
        """Bytes charged to this index, or zero after retirement."""
        return self._size

    def _property(self, frame: bytes | None) -> bytes | None:
        view = self._active()
        query = view._query
        extract = self._extract
        assert extract is not None and frame is not None
        value: Any = query._serializer.deserialize(frame)
        result = extract(value)
        if isawaitable(result):
            if iscoroutine(result):
                result.close()
            raise TypeError("Local index extractor must be synchronous")
        encoded = query.projection_frame(result)
        view._require_ready()
        return encoded

    def _prepare(self, changes: list[_Notice]) -> _IndexUpdates:
        # Bound the staged results independently. Delay failures too, since
        # re-dirtied keys must not affect the committed image or an index.
        staged: _IndexUpdates = {}
        remaining = self._limit
        for notice in changes:
            if self.closed:
                break
            key = notice.key
            assert key is not None
            if notice.kind == ViewChangeKind.DELETE or key not in self._active()._checking:
                continue
            try:
                value = self._property(notice.new)
                if self.closed or key not in self._active()._checking:
                    continue
                size = len(key) + len(value or b"")
                if size > remaining:
                    raise ViewCapacityError("View index byte limit exceeded")
                staged[key] = value
                remaining -= size
            except asyncio.CancelledError:
                staged[key] = RuntimeError("View index extraction cancelled")
            except Exception as error:
                staged[key] = error.with_traceback(None)
        return staged

    def _insert(self, key: bytes, value: bytes | None) -> None:
        if value not in self._buckets:
            self._buckets[value] = set()
            self._order = None
        self._buckets[value].add(key)
        self._size += len(key) + len(value or b"")
        if self._extract is not None:
            self._values[key] = value

    def _remove(self, key: bytes, old: bytes | None) -> None:
        value = self._values.pop(key) if self._extract is not None else old
        bucket = self._buckets[value]
        bucket.remove(key)
        self._size -= len(key) + len(value or b"")
        if not bucket:
            del self._buckets[value]
            self._order = None

    def _commit(self, changes: list[_Notice], staged: _IndexUpdates | None) -> None:
        # No user code here. Charge the final image, even if a new row
        # precedes the deletion that makes room for it.
        for notice in changes:
            key = notice.key
            assert key is not None
            if notice.kind != ViewChangeKind.INSERT:
                self._remove(key, notice.old)
            if notice.kind != ViewChangeKind.DELETE:
                value = notice.new if staged is None else staged[key]
                if isinstance(value, Exception):
                    self._retire(value)
                    return
                self._insert(key, value)
        if self._size > self._limit:
            self._retire(ViewCapacityError("View index byte limit exceeded"))

    def _retire(self, error: Exception) -> None:
        if self._view is not None:
            self._view._indexes.discard(self)
            self._view = None
            self._error = error
            self._buckets.clear()
            self._order = None
            self._size = 0
            self._extract = None
            self._values.clear()

    def _active(self) -> _ViewBase[K, Any]:
        if self._view is None:
            assert self._error is not None
            raise self._error.with_traceback(None)
        return self._view

    async def keys(self, value: E | None) -> tuple[K, ...]:
        """Decode detached matching keys in unspecified order. None selects null results.

        Equality uses the session-encoded value, including numeric widths.
        Use deterministic extraction with a canonical representation.
        """
        query = self._active()._query
        frame = self._null if value is None else query.projection_frame(value)
        # A custom serializer can synchronously invalidate the generation.
        self._active()
        return self._decode_keys(tuple(self._buckets.get(frame, ())))

    def _decode_keys(self, keys: tuple[bytes, ...]) -> tuple[K, ...]:
        query = self._active()._query
        result = tuple(query.event_key(key)[0] for key in keys)
        self._active()
        return result

    def between(
        self, lower: E | None = None, upper: E | None = None, *, include_lower: bool = True, include_upper: bool = True
    ) -> ViewRange[K]:
        """Describe a local range without reading its keys yet."""
        return ViewRange(self, lower, upper, include_lower, include_upper)

    async def range_keys(
        self,
        lower: E | None = None,
        upper: E | None = None,
        *,
        include_lower: bool = True,
        include_upper: bool = True,
    ) -> tuple[K, ...]:
        """Return keys in ascending indexed order, breaking ties by serialized key bytes.

        Use string or numeric projections. A missing bound leaves that end open.
        Null projections are excluded. Use keys(None) for that bucket.
        """
        return self._decode_keys(self._range(lower, upper, include_lower, include_upper))

    def _range(self, lower: E | None, upper: E | None, include_lower: bool, include_upper: bool) -> tuple[bytes, ...]:
        query = self._active()._query
        if type(include_lower) is not bool or type(include_upper) is not bool:
            raise TypeError("Range inclusion flags must be bools")

        def bound(value: E | None) -> _Rank | None:
            if value is None:
                return None
            result = _rank(value, self._java_strings)
            query.projection_frame(value)
            self._active()
            return result

        def rank(frame: bytes) -> _Rank:
            value: object = query._serializer.deserialize(frame)
            self._active()
            return _rank(value, self._java_strings)

        low, high = bound(lower), bound(upper)
        # Cache only references to non-null frames. Sorting decodes each
        # distinct value once. A warm lookup decodes only binary search probes.
        if self._order is None:
            # Numeric ties can span exact frames such as POF Integer and Long.
            frames = [frame for frame in self._buckets if frame is not None and frame != self._null]
            ranked = sorted((rank(frame), frame) for frame in frames)
            self._order = tuple(
                tuple(frame for _, frame in tied) for _, tied in groupby(ranked, key=lambda pair: pair[0])
            )
        order = self._order

        def bucket_rank(tied: tuple[bytes, ...]) -> _Rank:
            return rank(tied[0])

        limits = [item for item in (low, high) if item is not None]
        if order:
            limits.extend((bucket_rank(order[0]), bucket_rank(order[-1])))
        if len({isinstance(value, str) for _, value in limits}) > 1:
            raise TypeError("Cannot mix string and numeric projections or bounds")
        left = bisect_left if include_lower else bisect_right
        right = bisect_right if include_upper else bisect_left
        start = 0 if low is None else left(order, low, key=bucket_rank)
        end = len(order) if high is None else right(order, high, key=bucket_rank)
        keys = []
        for tied in order[start:end]:
            keys.extend(sorted(key for frame in tied for key in self._buckets[frame]))
        return tuple(keys)

    async def close(self) -> None:
        """Drop only this index. Repeated closes are safe."""
        self._retire(RuntimeError("View index is closed"))

    async def __aenter__(self) -> Self:
        self._active()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()
