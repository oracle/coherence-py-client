# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent invalidating readers on a shared named cache."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Coroutine, Generic, Iterable, TypeVar, cast

from ._near import Mutation, NearCache
from .entry import MapEntry
from .event import MapEvent, _InternalListener
from .local_cache import CacheStats, NearCacheOptions
from .serialization import Serializer

if TYPE_CHECKING:
    from .client import _NearCacheClient

K = TypeVar("K")
V = TypeVar("V")
T = TypeVar("T")


class NearReader(Generic[K, V]):
    """A read-only, independently closable front opened by a cache's ``near()`` method.

    Reads use this reader's own invalidation, capacity and expiry settings.
    Write through the source cache. Close the reader explicitly or use it as
    an async context manager.
    """

    def __init__(
        self,
        cache: _NearCacheClient[K, Any],
        options: NearCacheOptions | None,
        serializer: Serializer,
        get: Callable[[K, V | None], Awaitable[V | None]],
        get_all: Callable[[set[K]], Awaitable[AsyncIterator[MapEntry[K, V]]]],
        *,
        encoded: bool = False,
    ) -> None:
        if options is None:
            options = NearCacheOptions(mode="invalidate", high_units=1000, ttl=60000)
        if options.mode in ("update", "refresh"):
            raise ValueError("Independent near readers require mode='invalidate', 'present', 'auto' or 'none'")
        if options.encoded and not encoded:
            raise ValueError("Use encoded().near() for framed POF reads")
        self._cache = cache
        self._get = get
        self._get_all = get_all
        self._front: NearCache[K, V] = NearCache(cache.name, options, serializer)
        self._closed = False
        self._generation = 0
        self._pending: set[asyncio.Task[Any]] = set()
        self._cleanup: asyncio.Task[None] | None = None
        self._listener = _InternalListener[K, Any](synchronous=True)
        self._listener.on_any(self._event)
        self._listener._on_lite_gap = self._reset

    async def _start(self) -> NearReader[K, V]:
        if self._front.options.mode in ("present", "auto"):
            self._front.listen_present(self._cache._events_manager, self._listener)
        elif self._front.options.mode == "invalidate":
            await self._cache.add_map_listener(self._listener, lite=True)
        try:
            self._check()
            group = self._cache._readers
            group.add(self)
            self._cache._events_manager._gap_handlers.add(self._reset)
            return self
        except BaseException:
            await self.close()
            raise

    @property
    def stats(self) -> CacheStats:
        """Hits, misses, bypasses, invalidations and residency for just this reader."""
        return self._front.stats

    @property
    def closed(self) -> bool:
        """Whether this reader or its source has been retired."""
        return self._closed or not self._cache.active or self._cache.session.closed

    def _check(self) -> None:
        if self.closed:
            raise RuntimeError("Near reader closed")

    async def _event(self, event: MapEvent[K, Any]) -> None:
        if self._closed:
            return
        try:
            key = self._front.event_identity(event._key_bytes)
        except Exception:
            # An unreadable key cannot safely be matched to an outstanding fill.
            self._front.disabled = True
            self._reset()
            return
        self._front.revoke(key)
        self._front.evict(key)

    def _reset(self) -> None:
        self._generation += 1
        self._front._invalidate()

    def _current(self, generation: int) -> bool:
        return (
            not self.closed
            and not self._front.disabled
            and self not in self._cache._readers._joining
            and generation == self._generation
            and not self._cache._events_manager._lite_gap
            and self._cache._events_manager._ready.is_set()
        )

    async def _run(self, operation: Callable[[Callable[[], bool]], Coroutine[Any, Any, T]]) -> T:
        from .client import _wait_for_cache

        self._check()
        generation = self._generation
        eligible = self._current(generation)

        async def read() -> T:
            await _wait_for_cache(self._cache)
            self._check()
            async with asyncio.timeout(self._cache._events_manager._timeout()):
                return await operation(lambda: eligible and self._current(generation))

        # Cancel only this reader's work, never the caller or the shared listener.
        task = asyncio.create_task(read())
        self._pending.add(task)
        try:
            # A cancelled caller also cancels the gather. If close() cancels
            # only our child, check the reader lifetime before taking its result.
            await asyncio.gather(task, return_exceptions=True)
            self._check()
            return task.result()
        finally:
            self._pending.discard(task)

    async def get(self, key: K) -> V | None:
        """Return the value or None for a missing key."""
        return await self.get_or_default(key, None)

    async def get_or_default(self, key: K, default_value: V | None = None) -> V | None:
        """Return the default only when the key is absent. Never cache defaults."""
        missing = cast(V, object())

        async def fetch() -> V | None:
            self._check()
            return await self._get(key, missing)

        value = await self._run(lambda current: self._front.read(key, current, fetch, missing=missing))
        return default_value if value is missing else value

    async def get_all(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]:
        """Return a detached batch of present entries. Missing keys are omitted."""

        async def fetch(batch: set[K]) -> AsyncIterator[MapEntry[K, V]]:
            self._check()
            return await self._get_all(batch)

        return await self._run(lambda current: self._front.read_all(keys, current, fetch))

    def _retire(self) -> None:
        self._closed = True
        self._cache._readers.discard(self)
        self._cache._events_manager._gap_handlers.discard(self._reset)
        self._reset()
        for task in self._pending:
            task.cancel()

    async def close(self) -> None:
        """Retire pending reads and detach this registration. Safe to repeat."""
        if not self._closed:
            self._retire()
            if self._front.options.mode == "none":
                return
            manager = self._cache._events_manager
            cleanup = (
                self._front.drain_present()
                if self._front.options.mode in ("present", "auto")
                else manager._discard_listener(self._listener, manager._normalize(None))
            )
            self._cleanup = asyncio.create_task(cleanup)
        if self._cleanup is not None:
            await asyncio.shield(self._cleanup)

    async def __aenter__(self) -> NearReader[K, V]:
        self._check()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()


class _ReaderGroup:
    """One group per cache lifetime. Track writes even before the first reader opens."""

    def __init__(self) -> None:
        self.active: set[NearReader[Any, Any]] = set()
        self._joining: dict[NearReader[Any, Any], tuple[int, int]] = {}
        self._writes = 0
        self._sequence = 0

    def add(self, reader: NearReader[Any, Any]) -> None:
        self.active.add(reader)
        if self._writes:
            # Only writes that predate this reader lack per-key reservations.
            # Later unrelated writes must not extend the initial bypass.
            self._joining[reader] = self._sequence, self._writes

    def discard(self, reader: NearReader[Any, Any]) -> None:
        self.active.discard(reader)
        self._joining.pop(reader, None)

    def begin(self) -> int:
        self._writes += 1
        self._sequence += 1
        return self._sequence

    def settled(self, sequence: int) -> None:
        self._writes -= 1
        if self._joining:
            for reader, (last, remaining) in tuple(self._joining.items()):
                if sequence <= last:
                    if remaining == 1:
                        del self._joining[reader]
                    else:
                        self._joining[reader] = last, remaining - 1


class _CacheMutation(Mutation[K, V]):
    """Apply the same before/after fences to all current fronts, including encoded readers."""

    def __init__(
        self, cache: _NearCacheClient[K, V], keys: Iterable[K] | None, *, identities: tuple[bytes, ...] | None = None
    ):
        super().__init__(cache._near_cache, keys, identities=identities)
        self._group: _ReaderGroup | None = cache._readers
        self._others: list[Mutation[Any, Any]] = []
        self._sequence = cache._readers.begin()
        try:
            for reader in cache._readers.active:
                self._others.append(Mutation(reader._front, keys, identities=identities))
        except BaseException:
            self.finish(True)
            raise

    @classmethod
    def for_frames(cls, cache: _NearCacheClient[K, V], frames: Iterable[bytes]) -> _CacheMutation[K, V]:
        """Fence the identities already bound to the outgoing request."""
        identities = tuple(cache._serializer._key_identity(frame) for frame in frames)
        return cls(cache, None, identities=identities)

    def finish(self, failed: bool) -> None:
        group, self._group = self._group, None
        if group is None:
            return
        super().finish(failed)
        for mutation in self._others:
            mutation.finish(failed)
        self._others.clear()
        group.settled(self._sequence)
