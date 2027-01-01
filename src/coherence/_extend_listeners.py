# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native Extend registrations, routed by the same identities as cache operations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from . import _extend
from . import _extend_notice as notice
from . import _extend_operations as op
from .event import MapEvent, MapListener, _EncodedKey, _KeySetListener, _ListenerGroup, _MapEventsManager
from .filter import MapEventFilter, _EncodedEventFilter

if TYPE_CHECKING:
    from ._extend_client import _ExtendCache

K = TypeVar("K")
V = TypeVar("V")


@dataclass(frozen=True)
class _Target(_EncodedKey):
    binary: bytes


class ExtendEvents(_MapEventsManager[K, V]):
    def __init__(self, cache: _ExtendCache[K, V]):
        super().__init__(cache, cache._owner, cache._owner._codec, cache._internal_emitter)
        self._parent = cache
        self.lifecycle = False
        self._priming_task: asyncio.Task[notice.EntryEvent] | None = None
        self._retiring = False

    def _retire_transport(self) -> None:
        # A failed replay may already have installed a subset of the routes.
        # Release/close unbind only this cache, never its siblings.
        if self._priming_task is not None:
            self._priming_task.cancel()
        connection = self._parent._owner._connection
        if not self._closed and connection is not None:
            self._retiring = True
            try:
                connection._retire()
            finally:
                self._retiring = False

    def gap(self) -> None:
        if self._closed or self._retiring:
            return
        if self._key_map or self._filter_map or self.lifecycle:
            super()._lost()
        else:
            self._invalidate()
            self._ready.set()

    async def _restore_transport(self) -> None:
        if self.lifecycle:
            await self._install(None, _extend._deadline(self._timeout()))

    async def _change(
        self,
        listener: MapListener[K, V],
        target: K | _EncodedKey | MapEventFilter[K, V] | _EncodedEventFilter,
        lite: bool | None,
    ) -> None:
        if isinstance(target, MapEventFilter):
            frozen: _EncodedKey | _EncodedEventFilter = _EncodedEventFilter(
                self._serializer.serialize_control(target), False
            )
        elif isinstance(target, _EncodedEventFilter):
            frozen = target
        else:
            if isinstance(target, _EncodedKey):
                key = self._serializer.deserialize_key(target.frame)
                binding = op.Key.from_frame(self._serializer, key, target.frame)
            else:
                binding = op.Key.freeze(self._serializer, target)
            frozen = _Target(binding.frame, binding.binary)
        if lite is None and not self._ready.is_set():
            await self._discard_listener(listener, frozen)
        else:
            await super()._change(listener, frozen, lite)

    async def _install(self, request: op.Request[None] | None, deadline: float) -> None:
        generation = self._generation
        cache = self._parent
        owner = cache._owner

        async def install() -> None:
            cache._check_active()
            connection = await owner._current(deadline)
            channel = await connection.ensure(cache.name, deadline)
            cache._check_active()
            if generation != self._generation:
                raise ConnectionError("Listener connection changed")
            connection.watch()
            if request is not None:
                await channel.execute(request, deadline)

        await owner._run(deadline, len(request.fields) if request else 0, install)

    async def _send(self, group: _ListenerGroup[K, V], subscribe: bool) -> None:
        deadline = _extend._deadline(self._timeout())
        generation = self._generation
        target = group.target
        lite, sync, prime = group.options
        if isinstance(target, _EncodedEventFilter):
            data = op.inline(target.data)
        elif isinstance(target, _Target):
            data = target.binary
        else:
            raise ValueError("Expected a frozen Extend listener")
        if not (prime and group.request_options):
            await self._install(notice.listener(data, group.filter_id, subscribe, lite), deadline)
            group.installed_options = (lite, sync, False) if subscribe else None
        if subscribe and prime:
            await self._prime_route(group, data, generation, deadline)
        if generation != self._generation or self._closed:
            raise ConnectionError("Listener registration retired")

    async def _prime_route(self, group: _ListenerGroup[K, V], data: bytes, generation: int, deadline: float) -> None:
        try:
            message = await self._refresh(data, group.key_frame, deadline)
            if self._generation != generation or self._closed:
                raise ConnectionError("Registration retired during priming")
            await self._deliver_initial(group, message, generation)
        except BaseException:
            if not self._closed and generation == self._generation:
                self._lost()
            raise

    async def _deliver_initial(self, group: _ListenerGroup[K, V], message: notice.EntryEvent, generation: int) -> None:
        if self._prime is not None:
            await self._deliver(message)
            return
        # Replay refreshes current priming owners only. Independent
        # key and filter owners must not see this synthetic value.
        owners = {}
        for listener in group.listeners:
            if listener.priming:
                owner = listener.owner if isinstance(listener, _KeySetListener) else listener
                owners[id(owner)] = owner
        self._enqueue(MapEvent(self._parent, message, self._serializer), list(owners.values()), generation)

    async def _refresh(self, binary: bytes, key: bytes | None, deadline: float) -> notice.EntryEvent:
        session = self._parent._owner
        task = asyncio.create_task(session._run(deadline, len(binary), lambda: self._initial(binary, key, deadline)))
        self._priming_task = task
        try:
            # Cancelling the caller cancels the gather and propagates. Only an
            # independently retired child should become a connection failure.
            await asyncio.gather(task, return_exceptions=True)
            if task.cancelled():
                raise ConnectionError("Priming connection retired")
            return task.result()
        finally:
            self._priming_task = None

    async def _initial(self, binary: bytes, key: bytes | None, deadline: float) -> notice.EntryEvent:
        # Java keeps priming on the physical key route and may suppress old
        # values on subsequent updates. Keep the ordinary subscription intact.
        owner = self._parent._owner
        self._parent._check_active()
        connection = await owner._route.connect(owner._codec, deadline)
        received: asyncio.Queue[notice.EntryEvent | None] = asyncio.Queue(maxsize=1)

        def retired() -> None:
            if received.empty():
                received.put_nowait(None)

        connection.on_retire = retired

        async def collect(channel: _extend.Cache, message: notice.EntryEvent | None, closed: bool) -> None:
            if message is None:
                raise ConnectionError("Priming channel retired")
            if message.priming:
                if not message.synthetic or message.key != key or received.full():
                    raise ConnectionError("Invalid priming event")
                await received.put(message)

        try:
            channel = await connection.ensure(self._parent.name, deadline)
            connection.on_notification = collect
            connection.watch()
            await channel.execute(notice.listener(binary, 0, True, False, priming=True), deadline)
            async with asyncio.timeout_at(deadline):
                result = await received.get()
                if result is None:
                    raise ConnectionError("Priming connection retired before initial event")
                return result
        finally:
            await connection.close()
