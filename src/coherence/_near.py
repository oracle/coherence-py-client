# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Near-cache read admission and mutation fences, confined to the cache event loop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from types import TracebackType
from typing import Any, Generic, TypeVar

from .entry import MapEntry
from .local_cache import LocalCache, NearCacheOptions
from .util import cur_time_millis

K = TypeVar("K")
V = TypeVar("V")


class NearCache(LocalCache[K, V]):
    """Only the current reservation may publish a result. No RPC holds a cache lock."""

    _LIMIT = 256

    def __init__(self, name: str, options: NearCacheOptions) -> None:
        super().__init__(name, options)
        self._fills: dict[K, asyncio.Event] = {}
        self._active = 0
        self._available = asyncio.Event()
        self._writes: dict[K, int] = {}
        self._global_writes = 0

    def revoke(self, key: K) -> None:
        # An event for a nonresident key still invalidates a pending fill.
        owner = self._fills.pop(key, None)
        if owner is not None:
            owner.set()
            self._available.set()

    def _invalidate(self) -> None:
        for key in tuple(self._fills):
            self.revoke(key)
        self._available.set()
        super()._invalidate()

    def _reserve(self, keys: set[K]) -> dict[K, asyncio.Event]:
        owners = {key: asyncio.Event() for key in keys}
        self._active += len(owners)
        self._fills.update(owners)
        return owners

    def _finish(self, owners: dict[K, asyncio.Event]) -> None:
        # Revoked reads count against the limit until their RPC terminates.
        for key, owner in owners.items():
            if self._fills.get(key) is owner:
                self.revoke(key)
        self._active -= len(owners)
        self._available.set()

    def blocked(self, key: K) -> bool:
        return bool(self._global_writes or key in self._writes)

    async def read(self, key: K, current: Callable[[], bool], fetch: Callable[[], Awaitable[V | None]]) -> V | None:
        # Joiners wait for the owner to settle or lose its reservation. Cancellation
        # of either caller never cancels another caller's read.
        while current() and key in self._fills:
            await self._fills[key].wait()
        if not current() or self.blocked(key):
            return await fetch()
        if self._active >= self._LIMIT:
            self._expire()
            if key not in self.storage:
                return await fetch()
        value = await self.get(key)
        if value is not None:
            return value
        owners = self._reserve({key})
        start = cur_time_millis()
        try:
            value = await fetch()
            if value is not None and current() and self._fills.get(key) is owners[key]:
                await self.put(key, value)
            return value
        finally:
            self._finish(owners)
            self.stats._register_misses_millis(cur_time_millis() - start)

    async def read_all(
        self,
        keys: set[K],
        current: Callable[[], bool],
        fetch: Callable[[set[K]], Awaitable[AsyncIterator[MapEntry[K, V]]]],
    ) -> AsyncIterator[MapEntry[K, V]]:
        remaining = set(keys)
        results: list[MapEntry[K, V]] = []
        while remaining:
            if not current() or self._global_writes:
                results.extend([entry async for entry in await fetch(remaining)])
                break
            # Do not hold a reservation while waiting for another reader's key.
            batch, bypass = self._plan(remaining)
            if not batch and not bypass:
                self._available.clear()
                await self._available.wait()
                continue
            remaining.difference_update(batch, bypass)
            local = await self.get_all(batch)
            results.extend(MapEntry(k, v) for k, v in local.items())
            missing = batch.difference(local)
            if missing or bypass:
                results.extend(await self._load_batch(missing, bypass, current, fetch))

        async def entries() -> AsyncIterator[MapEntry[K, V]]:
            for item in results:
                yield item

        return entries()

    def _plan(self, remaining: set[K]) -> tuple[set[K], set[K]]:
        batch: set[K] = set()
        bypass: set[K] = set()
        space = self._LIMIT - self._active
        self._expire()
        for key in remaining:
            if key in self._writes:
                bypass.add(key)
            elif key in self.storage:
                batch.add(key)
            elif space and key not in self._fills:
                batch.add(key)
                space -= 1
            if len(batch) + len(bypass) >= self._LIMIT:
                break
        return batch, bypass

    async def _load_batch(
        self,
        missing: set[K],
        bypass: set[K],
        current: Callable[[], bool],
        fetch: Callable[[set[K]], Awaitable[AsyncIterator[MapEntry[K, V]]]],
    ) -> list[MapEntry[K, V]]:
        owners = self._reserve(missing)
        start = cur_time_millis()
        try:
            # A row is provisional until the matching Complete or clean EOF.
            requested = missing | bypass
            rows = [entry async for entry in await fetch(requested.copy())]
            for row in rows:
                if row.key not in requested:
                    raise ValueError("Unexpected or duplicate key in get_all response")
                requested.remove(row.key)
            if current():
                for item in rows:
                    key = item.key
                    if item.value is not None and key in owners and self._fills.get(key) is owners[key]:
                        await self.put(key, item.value)
            return rows
        finally:
            self._finish(owners)
            if missing:
                self.stats._register_misses_millis(cur_time_millis() - start)


class Mutation(Generic[K, V]):
    """Fence affected reads from dispatch through completion, even on ambiguous failure."""

    def __init__(self, near: NearCache[K, V] | None, keys: Iterable[K] | None = None):
        self._near = near
        self._prior: dict[K, Any] = {}
        self.unchanged = False
        if near is None:
            return
        if keys is not None:
            for key in keys:
                if len(self._prior) + len(near._writes) >= near._LIMIT:
                    self._prior.clear()
                    break
                self._prior[key] = near.storage.get(key)
        if not self._prior:
            # Empty selectors and predicates may address the entire cache.
            near._global_writes += 1
            near._invalidate()
        else:
            for key in self._prior:
                near.revoke(key)
                near._writes[key] = near._writes.get(key, 0) + 1

    def finish(self, failed: bool) -> None:
        near, self._near = self._near, None
        if near is None:
            return
        if not self._prior:
            near._global_writes -= 1
            near._invalidate()
            return
        for key, previous in self._prior.items():
            near.revoke(key)
            near._writes[key] -= 1
            if not near._writes[key]:
                del near._writes[key]
            # Preserve synchronous listener refreshes and confirmed no-op conditionals.
            # A missing event or an uncertain write outcome must force a backing read.
            if failed or (not self.unchanged and near.storage.get(key) is previous):
                near._discard(key)
        self._prior.clear()

    def __enter__(self) -> Mutation[K, V]:
        return self

    def __exit__(self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.finish(typ is not None)
