# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Near-cache read admission and mutation fences, confined to the cache event loop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextvars import Context
from time import monotonic_ns
from types import TracebackType
from typing import Any, Generic, TypeVar, cast

from .entry import MapEntry
from .event import MapListener, _EncodedKey, _MapEventsManager
from .local_cache import LocalCache, LocalEntry, NearCacheOptions
from .pof import PofFrame
from .serialization import Serializer
from .util import cur_time_millis

K = TypeVar("K")
V = TypeVar("V")


class _Present:
    """One front's interest in shared, ACKed key listener groups."""

    def __init__(
        self, front: NearCache[Any, Any], manager: _MapEventsManager[Any, Any], listener: MapListener[Any, Any]
    ) -> None:
        self._front = front
        self._manager = manager
        self._listener = listener
        self._targets: dict[bytes, _EncodedKey] = {}
        self._retiring: set[bytes] = set()
        self._worker: asyncio.Task[None] | None = None
        self._changes = asyncio.Lock()
        self._timer: asyncio.TimerHandle | None = None

    async def watch(self, key: bytes, frame: bytes, owner: asyncio.Event) -> None:
        # Serialize re-acquisition with pending removals. A revoked reservation
        # may finish its read, but it can no longer install an entry.
        async with self._changes:
            if owner.is_set() or key in self._targets:
                return
            if len(self._targets) - len(self._front.storage) >= self._front._LIMIT:
                # Bound the pending cleanup backlog when the proxy is slow.
                self._front.revoke(key)
                return
            target = _EncodedKey(frame)
            await self._manager._change(self._listener, target, True)
            self._targets[key] = target
            self.idle(key)

    def idle(self, key: bytes) -> None:
        if key not in self._targets or key in self._front._fills or key in self._front.storage:
            return
        self._retiring.add(key)
        if self._worker is None:
            # Invalidation can run on the stream reader that must deliver
            # our unsubscribe ACK. Never await a removal on that reader.
            self._worker = asyncio.create_task(self._retire(), context=Context())

    async def _retire(self) -> None:
        try:
            while self._retiring:
                async with self._changes:
                    key = self._retiring.pop()
                    if key in self._front._fills or key in self._front.storage:
                        continue
                    target = self._targets.pop(key)
                    await self._manager._discard_listener(self._listener, target)
        finally:
            self._worker = None

    async def drain(self) -> None:
        # An interrupted cold read may still be compensating for a late ACK.
        async with self._changes:
            worker = self._worker
        if worker is not None:
            await worker

    def reset(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        for key in self._targets:
            self.idle(key)

    def schedule(self) -> None:
        # Unlike an all-entry front, an idle reader must release expiring
        # subscriptions even if the application never makes another call.
        if self._timer is None and self._front._expiries:
            due = max(min(self._front._expiries) + 1, self._front._next_expiry)
            delay = max(1, due - cur_time_millis()) / 1000
            self._timer = asyncio.get_running_loop().call_later(delay, self._expire, context=Context())

    def _expire(self) -> None:
        self._timer = None
        self._front._expire()
        self.schedule()


class NearCache(LocalCache[Any, Any], Generic[K, V]):
    """Only the current reservation may publish a result. No RPC holds a cache lock."""

    _LIMIT = 256

    def __init__(self, name: str, options: NearCacheOptions, serializer: Serializer) -> None:
        super().__init__(name, options)
        # Only legacy JSON update mode keeps Python objects. All other modes
        # fence local writes by evicting both before and after the operation.
        self._codec = serializer
        self._serialized = options.mode != "update"
        self._present: _Present | None = None
        self.disabled = False
        self._fills: dict[Any, asyncio.Event] = {}
        self._active = 0
        self._available = asyncio.Event()
        self._writes: dict[Any, int] = {}
        self._global_writes = 0
        # Listener-free entries use exact monotonic deadlines instead of
        # LocalCache's quarter-second wall-clock expiry buckets.
        self._deadlines: dict[bytes, int] = {}

    def _deadline(self) -> int:
        return monotonic_ns() + self.options.ttl * 1_000_000 if self.options.mode == "none" else 0

    async def _admit(self, key: bytes, data: Any, owner: asyncio.Event, deadline: int) -> None:
        # Application serializers can re-enter the cache or invalidate a fill.
        if self._fills.get(key) is not owner:
            return
        if not deadline:
            await self.put(key, data)
        elif monotonic_ns() < deadline:
            await self.put(key, data, ttl=0)
            if key in self.storage:
                self._deadlines[key] = deadline
                if not self._next_expiry or deadline < self._next_expiry:
                    self._next_expiry = deadline

    def _expire(self) -> None:
        if self.options.mode != "none":
            super()._expire()
            return
        if not self._deadlines:
            return
        now = monotonic_ns()
        if now < self._next_expiry:
            return
        due = [k for k, end in self._deadlines.items() if end <= now]
        for key in due:
            self._discard(key)
        self._next_expiry = min(self._deadlines.values(), default=0)
        if due:
            self.stats._register_expires(len(due), (monotonic_ns() - now) // 1_000_000)

    def listen_present(self, manager: _MapEventsManager[Any, Any], listener: MapListener[Any, Any]) -> None:
        self._present = _Present(self, manager, listener)

    async def drain_present(self) -> None:
        if self._present is not None:
            await self._present.drain()

    def _discard(self, key: Any) -> Any:
        self._deadlines.pop(key, None)
        previous = super()._discard(key)
        if self._present is not None:
            self._present.idle(key)
        return previous

    def _register_expiry(self, entry: LocalEntry[Any, Any]) -> None:
        super()._register_expiry(entry)
        if self._present is not None:
            self._present.schedule()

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

    def _encode(self, value: V, received: V | PofFrame | None) -> Any:
        if self.options.mode == "refresh" and isinstance(received, PofFrame):
            return received.data
        return value if not self._serialized else self._codec.serialize(value)

    async def refresh(self, key: bytes, data: bytes) -> None:
        # No application value readers on the event stream. Validate structure
        # now and run the caller's typed decoder on each local read.
        self._expire()
        if self.blocked(key) or key not in self.storage:
            return
        if not data or (not self.options.encoded and data == b"\x15\x64"):
            self.evict(key)
            return
        try:
            frame = PofFrame(data)
        except ValueError:
            self.evict(key)
            return
        await self.put(key, frame.data)

    def _hit(self, key: bytes, stored: Any) -> V | None:
        if not self._serialized:
            return stored
        if self.options.mode != "refresh":
            return self._codec.deserialize(stored)
        try:
            value: V | None = self._codec.deserialize(stored)
        except Exception:
            # A structurally valid event may be incompatible with this
            # registry. Fall through to the authoritative read once.
            value = None
        if value is None:
            self.evict(key)
            # LocalCache counted this candidate before decoding. Account
            # for a miss when we reserve the replacement read.
            self.stats._hits -= 1
        return value

    def _received(self, value: V | PofFrame | None) -> V | None:
        if self.options.mode == "refresh" and not self.options.encoded and isinstance(value, PofFrame):
            return self._codec.deserialize(value.data)
        return cast(V | None, value)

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
            if self._present is not None:
                self._present.idle(key)

    def _invalidate(self) -> None:
        for key in tuple(self._fills):
            self.revoke(key)
        self._available.set()
        self._expire()
        self.stats._invalidations += len(self.storage)
        super()._invalidate()
        self._deadlines.clear()
        if self._present is not None:
            self._present.reset()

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
        fetch: Callable[[], Awaitable[V | PofFrame | None]],
        *,
        missing: V | None = None,
    ) -> V | None:
        # Joiners wait for the owner to settle or lose its reservation. Cancellation
        # of either caller never cancels another caller's read.
        frame = self._codec.serialize_key(original)
        key = self._codec._key_identity(frame)
        while current() and key in self._fills:
            await self._fills[key].wait()
            if key != self.identity(original):
                raise ValueError("Cache key changed while waiting for a pending read")
        if not current() or self.blocked(key):
            self.stats._bypasses += 1
            return self._received(await fetch())
        if self._active >= self._LIMIT:
            self._expire()
            if key not in self.storage:
                self.stats._bypasses += 1
                return self._received(await fetch())
        cached = await self.get(key)
        if cached is not None:
            hit = self._hit(key, cached)
            if hit is not None:
                return hit
            self.stats._register_miss()
            if self._active >= self._LIMIT:
                return self._received(await fetch())
        deadline = self._deadline()
        owners = self._reserve({key})
        start = cur_time_millis()
        try:
            if self._present is not None:
                await self._present.watch(key, frame, owners[key])
                if self.identity(original) != key:
                    raise ValueError("Cache key changed while subscribing")
            received = await fetch()
            value = self._received(received)
            # Return the caller's absence sentinel unchanged, without admitting
            # it as a value. A typed null is also ineligible for admission.
            if value is not None and value is not missing and current() and self._fills.get(key) is owners[key]:
                await self._admit(key, self._encode(value, received), owners[key], deadline)
            return value
        finally:
            self._finish(owners)
            self.stats._register_misses_millis(cur_time_millis() - start)

    async def read_all(
        self,
        keys: set[K],
        current: Callable[[], bool],
        fetch: Callable[[set[K]], Awaitable[AsyncIterator[MapEntry[K, V] | MapEntry[K, PofFrame]]]],
    ) -> AsyncIterator[MapEntry[K, V]]:
        frames = {self._codec._key_identity(frame): frame for frame in self._codec._read_keys(keys)}
        remaining = set(frames)
        results: list[MapEntry[K, V]] = []
        while remaining:
            if not current() or self._global_writes:
                results.extend(await self._load_batch(set(), remaining, current, fetch, frames))
                break
            # Do not hold a reservation while waiting for another reader's key.
            batch, bypass = self._plan(remaining)
            if not batch and not bypass:
                self._available.clear()
                await self._available.wait()
                continue
            remaining.difference_update(batch, bypass)
            local = await self.get_all(batch)
            missing = batch.difference(local)
            for k, v in local.items():
                hit = self._hit(k, v)
                if hit is not None:
                    results.append(MapEntry(self._codec.deserialize_key(k), hit))
                elif self._active + len(missing) < self._LIMIT:
                    self.stats._register_miss()
                    missing.add(k)
                else:
                    remaining.add(k)
            if missing or bypass:
                results.extend(await self._load_batch(missing, bypass, current, fetch, frames))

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
        fetch: Callable[[set[K]], Awaitable[AsyncIterator[MapEntry[K, V] | MapEntry[K, PofFrame]]]],
        frames: dict[bytes, bytes],
    ) -> list[MapEntry[K, V]]:
        deadline = self._deadline()
        owners = self._reserve(missing)
        start = cur_time_millis()
        try:
            # A row is provisional until the matching Complete or clean EOF.
            requested = missing | bypass
            self.stats._bypasses += len(bypass)
            keys = self._keys(requested)
            if self._present is not None:
                for key, owner in owners.items():
                    await self._present.watch(key, frames[key], owner)
            stream = await fetch(keys)
            try:
                replies = [entry async for entry in stream]
            except BaseException:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
                raise
            # Validate and encode the whole batch before publishing its first row.
            staged: dict[Any, Any] = {}
            rows: list[MapEntry[K, V]] = []
            for row in replies:
                key = self.identity(row.key)
                if row._key_bytes is not None and self._codec._key_identity(row._key_bytes) != key:
                    raise ValueError("Non-reproducible key in get_all response")
                if key not in requested:
                    raise ValueError("Unexpected or duplicate key in get_all response")
                requested.remove(key)
                value = self._received(row.value)
                if self.options.mode == "refresh" and not self.options.encoded:
                    decoded = MapEntry(row.key, cast(V, value))
                    decoded._key_bytes = row._key_bytes
                    rows.append(decoded)
                else:
                    rows.append(cast(MapEntry[K, V], row))
                if value is not None and key in owners and self._fills.get(key) is owners[key]:
                    staged[key] = self._encode(value, row.value)
            if current():
                for key, value in staged.items():
                    await self._admit(key, value, owners[key], deadline)
            return rows
        finally:
            self._finish(owners)
            if missing:
                self.stats._register_misses_millis(cur_time_millis() - start)


class Mutation(Generic[K, V]):
    """Fence affected reads from dispatch through completion, even on ambiguous failure."""

    def __init__(
        self,
        near: NearCache[K, V] | None,
        keys: Iterable[K] | None = None,
        *,
        identities: tuple[bytes, ...] | None = None,
    ):
        self._near = near
        self._prior: dict[Any, Any] = {}
        self.unchanged = False
        if near is None:
            return
        # Bundlers freeze keys before admission. A later serialization of
        # a mutable application object could fence a different identity.
        targets = (near.identity(key) for key in keys) if keys is not None else identities
        if targets is not None:
            for identity in targets:
                if len(self._prior) + len(near._writes) >= near._LIMIT:
                    self._prior.clear()
                    break
                self._prior[identity] = near.storage.get(identity)
        if not self._prior:
            # Empty selectors and predicates may address the entire cache.
            near._global_writes += 1
            near._invalidate()
        else:
            for key in self._prior:
                near.revoke(key)
                if near._serialized:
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
            if near._serialized or failed or (not self.unchanged and near.storage.get(key) is previous):
                near.evict(key)
        self._prior.clear()

    def __enter__(self) -> Mutation[K, V]:
        return self

    def __exit__(self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.finish(typ is not None)
