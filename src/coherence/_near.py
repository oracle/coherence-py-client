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
from .serialization import Serializer
from .util import cur_time_millis

K = TypeVar("K")
V = TypeVar("V")


class NearCache(LocalCache[Any, Any], Generic[K, V]):
    """Only the current reservation may publish a result. No RPC holds a cache lock."""

    _LIMIT = 256

    def __init__(self, name: str, options: NearCacheOptions, serializer: Serializer) -> None:
        super().__init__(name, options)
        # Invalidate mode owns immutable frames. Legacy update mode keeps Python objects.
        self._codec = serializer
        self._invalidate_only = options.mode == "invalidate"
        self.disabled = False
        self._fills: dict[Any, asyncio.Event] = {}
        self._active = 0
        self._available = asyncio.Event()
        self._writes: dict[Any, int] = {}
        self._global_writes = 0

    def identity(self, key: K) -> bytes:
        return self._codec._key_identity(self._codec.serialize_key(key))

    def event_identity(self, frame: bytes) -> bytes:
        if self._codec.format == "pof":
            self._codec.deserialize_key(frame)  # validate the POF key before admission
        return self._codec._key_identity(frame)

    def _keys(self, identities: set[Any]) -> set[K]:
        keys = {self._codec.deserialize_key(i) for i in identities}
        if {self.identity(k) for k in keys} != identities:
            raise ValueError("Cannot reproduce serialized cache keys")
        return keys

    def _encode(self, value: V) -> Any:
        return value if not self._invalidate_only else self._codec.serialize(value)

    def _decode(self, stored: Any) -> V:
        return stored if not self._invalidate_only else self._codec.deserialize(stored)

    def evict(self, key: Any) -> None:
        self._expire()
        if key in self.storage:
            self._discard(key)
            self.stats._invalidations += 1

    def revoke(self, key: Any) -> None:
        # An event for a nonresident key still invalidates a pending fill.
        owner = self._fills.pop(key, None)
        if owner is not None:
            owner.set()
            self._available.set()

    def _invalidate(self) -> None:
        for key in tuple(self._fills):
            self.revoke(key)
        self._available.set()
        self._expire()
        self.stats._invalidations += len(self.storage)
        super()._invalidate()

    def _reserve(self, keys: set[Any]) -> dict[Any, asyncio.Event]:
        owners = {key: asyncio.Event() for key in keys}
        self._active += len(owners)
        self._fills.update(owners)
        return owners

    def _finish(self, owners: dict[Any, asyncio.Event]) -> None:
        # Revoked reads count against the limit until their RPC terminates.
        for key, owner in owners.items():
            if self._fills.get(key) is owner:
                self.revoke(key)
        self._active -= len(owners)
        self._available.set()

    async def positive(self, key: K, current: bool) -> bool:
        identity = self.identity(key)
        if not current or self.blocked(identity):
            self.stats._bypasses += 1
            return False
        return await self.get(identity) is not None

    def blocked(self, key: Any) -> bool:
        return bool(self._global_writes or key in self._writes)

    async def read(
        self,
        original: K,
        current: Callable[[], bool],
        fetch: Callable[[], Awaitable[V | None]],
        *,
        missing: V | None = None,
    ) -> V | None:
        # Joiners wait for the owner to settle or lose its reservation. Cancellation
        # of either caller never cancels another caller's read.
        key = self.identity(original)
        while current() and key in self._fills:
            await self._fills[key].wait()
            if key != self.identity(original):
                raise ValueError("Cache key changed while waiting for a pending read")
        if not current() or self.blocked(key):
            self.stats._bypasses += 1
            return await fetch()
        if self._active >= self._LIMIT:
            self._expire()
            if key not in self.storage:
                self.stats._bypasses += 1
                return await fetch()
        cached = await self.get(key)
        if cached is not None:
            return self._decode(cached)
        owners = self._reserve({key})
        start = cur_time_millis()
        try:
            value = await fetch()
            # Return the caller's absence sentinel unchanged, without admitting
            # it as a value. A typed null is also ineligible for admission.
            if value is not None and value is not missing and current() and self._fills.get(key) is owners[key]:
                await self.put(key, self._encode(value))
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
        remaining = {self._codec._key_identity(frame) for frame in self._codec.serialize_keys(keys)}
        if len(remaining) != len(keys):
            raise ValueError("Multiple cache keys have the same encoding")
        results: list[MapEntry[K, V]] = []
        while remaining:
            if not current() or self._global_writes:
                results.extend(await self._load_batch(set(), remaining, current, fetch))
                break
            # Do not hold a reservation while waiting for another reader's key.
            batch, bypass = self._plan(remaining)
            if not batch and not bypass:
                self._available.clear()
                await self._available.wait()
                continue
            remaining.difference_update(batch, bypass)
            local = await self.get_all(batch)
            for k, v in local.items():
                original = self._codec.deserialize_key(k)
                results.append(MapEntry(original, self._decode(v)))
            missing = batch.difference(local)
            if missing or bypass:
                results.extend(await self._load_batch(missing, bypass, current, fetch))

        async def entries() -> AsyncIterator[MapEntry[K, V]]:
            for item in results:
                yield item

        return entries()

    def _plan(self, remaining: set[Any]) -> tuple[set[Any], set[Any]]:
        batch: set[Any] = set()
        bypass: set[Any] = set()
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
        missing: set[Any],
        bypass: set[Any],
        current: Callable[[], bool],
        fetch: Callable[[set[K]], Awaitable[AsyncIterator[MapEntry[K, V]]]],
    ) -> list[MapEntry[K, V]]:
        owners = self._reserve(missing)
        start = cur_time_millis()
        try:
            # A row is provisional until the matching Complete or clean EOF.
            requested = missing | bypass
            self.stats._bypasses += len(bypass)
            stream = await fetch(self._keys(requested))
            try:
                rows = [entry async for entry in stream]
            except BaseException:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
                raise
            # Validate and encode the whole batch before publishing its first row.
            staged: dict[Any, Any] = {}
            for row in rows:
                key = self.identity(row.key)
                if row._key_bytes is not None and self._codec._key_identity(row._key_bytes) != key:
                    raise ValueError("Non-reproducible key in get_all response")
                if key not in requested:
                    raise ValueError("Unexpected or duplicate key in get_all response")
                requested.remove(key)
                if row.value is not None and key in owners and self._fills.get(key) is owners[key]:
                    staged[key] = self._encode(row.value)
            if current():
                for key, value in staged.items():
                    await self.put(key, value)
            return rows
        finally:
            self._finish(owners)
            if missing:
                self.stats._register_misses_millis(cur_time_millis() - start)


class Mutation(Generic[K, V]):
    """Fence affected reads from dispatch through completion, even on ambiguous failure."""

    def __init__(self, near: NearCache[K, V] | None, keys: Iterable[K] | None = None):
        self._near = near
        self._prior: dict[Any, Any] = {}
        self.unchanged = False
        if near is None:
            return
        if keys is not None:
            for key in keys:
                if len(self._prior) + len(near._writes) >= near._LIMIT:
                    self._prior.clear()
                    break
                identity = near.identity(key)
                self._prior[identity] = near.storage.get(identity)
        if not self._prior:
            # Empty selectors and predicates may address the entire cache.
            near._global_writes += 1
            near._invalidate()
        else:
            for key in self._prior:
                near.revoke(key)
                if near._invalidate_only:
                    near.evict(key)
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
            if near._invalidate_only or failed or (not self.unchanged and near.storage.get(key) is previous):
                near.evict(key)
        self._prior.clear()

    def __enter__(self) -> Mutation[K, V]:
        return self

    def __exit__(self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.finish(typ is not None)
