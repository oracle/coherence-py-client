# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Read-only, locally materialized results of a backing cache query."""

from __future__ import annotations

import asyncio
from contextvars import Context
from copy import deepcopy
from enum import StrEnum
from typing import TYPE_CHECKING, Generic, TypeVar

from .entry import MapEntry
from .event import MapEvent, MapLifecycleEvent, _InternalListener, _MapEventsManager
from .filter import Filter

if TYPE_CHECKING:
    from .client import NamedMap

K = TypeVar("K")
V = TypeVar("V")


class ViewStatus(StrEnum):
    """Availability of a CacheView."""

    STARTING = "starting"
    READY = "ready"
    FAILED = "failed"
    CLOSED = "closed"


class CacheView(Generic[K, V]):
    """A read-only, eventually consistent result created with :meth:`NamedMap.view`.

    Reads use the last published image while changes are rechecked on the server.
    A lost subscription, truncate, failed query or capacity breach invalidates the
    view. Close it and open a fresh view to obtain a new image.
    """

    def __init__(self, cache: NamedMap[K, V], predicate: Filter, *, max_entries: int, max_dirty_keys: int):
        from ._repair import RepairQuery

        if type(max_entries) is not int or type(max_dirty_keys) is not int:
            raise ValueError("View limits must be integers")
        self._query = RepairQuery(cache, predicate, max_entries=max_entries, max_dirty_keys=max_dirty_keys)
        self._manager: _MapEventsManager[K, V] = cache._events_manager
        self._remove = self._query.remove_filter
        self._upsert = self._query.upsert_filter
        self._max_entries = max_entries
        self._max_dirty_keys = max_dirty_keys
        self._status = ViewStatus.STARTING
        self._error: Exception | None = None
        self._image: dict[bytes, MapEntry[K, V]] = {}
        self._dirty: dict[bytes, K] = {}
        self._checking: dict[bytes, K] = {}
        self._changed = asyncio.Event()
        self._started = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._generation = -1

    async def _start(self) -> CacheView[K, V]:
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

    def _require_ready(self) -> None:
        if self._error is not None:
            raise self._error
        if self._status != ViewStatus.READY:
            raise RuntimeError(f"View is {self._status}")

    async def wait_ready(self) -> None:
        """Wait for a complete initial result or raise the cause of failure."""
        if self._worker is None and self._status == ViewStatus.STARTING:
            raise RuntimeError("Create a view with await cache.view(predicate)")
        await self._started.wait()
        self._require_ready()

    async def get(self, key: K) -> V | None:
        """Return a copy of the local value, or None if the key is absent."""
        self._require_ready()
        entry = self._image.get(self._query._identity(key))
        return None if entry is None else deepcopy(entry.value)

    async def contains_key(self, key: K) -> bool:
        """Test membership independently of the value, including a stored None."""
        self._require_ready()
        return self._query._identity(key) in self._image

    async def size(self) -> int:
        """Return the number of entries in the published image."""
        self._require_ready()
        return len(self._image)

    async def snapshot(self) -> tuple[MapEntry[K, V], ...]:
        """Copy the entries, preserving distinct wire keys even when Python considers them equal."""
        self._require_ready()
        return deepcopy(tuple(self._image.values()))

    async def __aenter__(self) -> CacheView[K, V]:
        return await self._start()

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    def _stop(self, error: Exception | None) -> None:
        if self._status in (ViewStatus.STARTING, ViewStatus.READY):
            self._status = ViewStatus.FAILED if error else ViewStatus.CLOSED
            self._error = error
            self._image = {}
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

    def _gap(self) -> None:
        self._stop(ConnectionError("View subscription interrupted"))

    def _truncate(self, name: str) -> None:
        self._stop(ConnectionError("Source cache truncated"))

    def _mark(self, event: MapEvent[K, V]) -> None:
        # Runs on the reader. Payloads can be lite, duplicated or delayed.
        if self._status not in (ViewStatus.STARTING, ViewStatus.READY):
            return
        try:
            key, identity = self._query.event_key(event._key_bytes)
            # A later change supersedes the pending answer for this identity.
            self._checking.pop(identity, None)
            if identity not in self._dirty and len(self._dirty) + len(self._checking) >= self._max_dirty_keys:
                raise BufferError("Dirty key limit exceeded")
            self._dirty[identity] = key
            self._changed.set()
        except Exception as error:
            self._stop(error)

    def _check_generation(self) -> None:
        if self._manager._generation != self._generation or self._manager._closed:
            raise ConnectionError("View subscription interrupted")
        if self._status not in (ViewStatus.STARTING, ViewStatus.READY):
            raise asyncio.CancelledError

    async def _reconcile(self, image: dict[bytes, MapEntry[K, V]]) -> None:
        while self._dirty:
            self._checking, self._dirty = self._dirty, {}
            matches: dict[bytes, MapEntry[K, V]] = {}
            for batch in self._query.batches(self._checking.values()):
                matches.update(await self._query.read(batch))
                self._check_generation()
            # _mark removed keys changed during the read. Only apply clean answers.
            for identity in self._checking:
                image.pop(identity, None)
            for identity in self._checking:
                if identity in matches:
                    if len(image) >= self._max_entries:
                        raise BufferError("View entry limit exceeded")
                    image[identity] = matches[identity]
            self._checking.clear()
        self._changed.clear()

    async def _run(self, timeout: float) -> None:
        manager = self._manager
        listener = _InternalListener[K, V]().on_any(self._mark)
        remove, upsert = self._remove, self._upsert
        truncated = MapLifecycleEvent.TRUNCATED.value
        try:
            deadline = asyncio.get_running_loop().time() + timeout
            async with asyncio.timeout_at(deadline):
                await manager._wait_ready()
                self._generation = manager._generation
                manager._gap_handlers.add(self._gap)
                manager._emitter.on(truncated, self._truncate)
                await manager._register_filter_listener(listener, remove, lite=True)
                await manager._register_filter_listener(listener, upsert, lite=False)
                updated = await self._query.read()
                await self._reconcile(updated)
                self._check_generation()
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError
                self._image = updated
                self._status = ViewStatus.READY
                self._started.set()

            while True:
                await self._changed.wait()
                async with asyncio.timeout(manager._timeout()):
                    updated = self._image.copy()
                    await self._reconcile(updated)
                    self._check_generation()
                    self._image = updated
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
                await manager._discard_filter_listener(listener, upsert)
            finally:
                await manager._discard_filter_listener(listener, remove)
