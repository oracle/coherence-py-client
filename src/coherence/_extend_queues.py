# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicitly provisioned simple queues over isolated NamedCache 10 connections."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, TypeVar, cast

from . import _extend
from . import _extend_operations as op
from . import _extend_queue_wire as wire
from ._extend_notice import EntryEvent
from ._extend_wire import ProtocolError, Rejected
from .client import OperationNotSupportedError
from .queue import NamedDeque, NamedQueue, QueueLifecycleEvent
from .transport import VerifiedExtendQueue

if TYPE_CHECKING:
    from ._extend_client import ExtendSession

V = TypeVar("V")
T = TypeVar("T")


class Queues:
    def __init__(self, session: ExtendSession, declarations: tuple[VerifiedExtendQueue, ...]):
        self.session = session
        self.reserved = {q.name: q for q in declarations}
        self.handles: dict[str, _Queue[Any]] = {}

    async def get(self, name: str, *, deque: bool) -> NamedQueue[Any]:
        if type(name) is not str or not name.strip():
            raise ValueError("A queue name is required")
        spec = self.reserved.get(name)
        if spec is None or spec.deque != deque:
            raise OperationNotSupportedError("Declare the verified Extend queue name and kind first")
        deadline = _extend._deadline(self.session.options.request_timeout_seconds)
        return await self.session._run(deadline, len(name.encode()), lambda: self._acquire(spec, deadline))

    async def _acquire(self, spec: VerifiedExtendQueue, deadline: float) -> _Queue[Any]:
        current = self.handles.get(spec.name)
        if current is not None:
            current._check()
            return current
        conn = await self.session._route.connect(self.session._codec, deadline)
        try:
            cache = await conn.ensure(spec.name, deadline)
            await _verify(cache, spec.name, deadline)
            self.session._require_open()
            cls = _Deque if spec.deque else _Queue
            handle: _Queue[Any] = cls(self, spec, cache)
            self.handles[spec.name] = handle
            return handle
        except BaseException:
            await conn.close()
            raise

    async def close(self) -> None:
        await asyncio.gather(*(q._finish() for q in tuple(self.handles.values())))


async def _verify(cache: _extend.Cache, name: str, deadline: float) -> None:
    try:
        if not await cache.execute(wire.probe(name), deadline):
            raise OperationNotSupportedError("Expected a provisioned simple queue index")
        # Exercise QueuePeek without materializing an application value.
        await cache.execute(wire.read(name, False, False), deadline)
    except Rejected as exc:
        raise OperationNotSupportedError("Extend queue probe rejected") from exc


class _Queue(NamedQueue[V]):
    def __init__(self, registry: Queues, spec: VerifiedExtendQueue, cache: _extend.Cache):
        self._init_handle(spec.name)
        self._registry = registry
        self._expiry = spec.expiry
        self._cache = cache
        self._conn = cache._session
        self._pending = 0
        self._pending_bytes = 0
        self._conn.on_retire = self._retire
        self._conn.on_notification = self._notice
        self._conn.watch()

    @property
    def paged(self) -> bool:
        return False

    @property
    def active(self) -> bool:
        return not (self.released or self.destroyed or self._destroying or self._registry.session.closed)

    def _deadline(self) -> float:
        return _extend._deadline(self._registry.session.options.request_timeout_seconds)

    async def _notice(self, cache: _extend.Cache, event: EntryEvent | None, closed: bool) -> None:
        if event is not None:
            raise ProtocolError("Unexpected entry on a queue channel")
        if closed:
            # A channel close can precede our own CacheService destroy ACK.
            self._retire(destroyed=True)
            if not self._destroying:
                self._conn._writer.close()
        elif self.active:
            self._listeners.emit(QueueLifecycleEvent.TRUNCATED)

    def _retire(self, *, destroyed: bool = False) -> None:
        if self.released or self.destroyed:
            return
        self._destroyed = destroyed
        self._released = not destroyed
        if not self._destroying:
            self._unlink()
        event = QueueLifecycleEvent.DESTROYED if destroyed else QueueLifecycleEvent.RELEASED
        self._listeners.emit(event, final=True)

    def _unlink(self) -> None:
        if self._registry.handles.get(self.name) is self:
            del self._registry.handles[self.name]

    async def _finish(self) -> None:
        self._retire()
        self._unlink()
        conn = self._conn
        conn.on_retire = None
        # Wake an interrupted operation as a connection loss, preserving
        # uncertainty for a dispatched write without cancelling the caller.
        conn._writer.close()
        if conn._expect_reply:
            conn._reader.set_exception(ConnectionError("Extend queue closed"))
        async with conn._gate:
            await conn.close()

    async def release(self) -> None:
        if self.active:
            await self._finish()

    async def destroy(self) -> None:
        self._check()
        deadline = self._deadline()
        self._destroying = True
        try:
            await self._conn.destroy(self._cache, deadline)
            self._retire(destroyed=True)
        finally:
            # A cancelled waiter has not sent a destroy. Leave the handle
            # usable unless we have a terminal notice, reply or connection loss.
            self._destroying = False
            if self.released or self.destroyed:
                await self._finish()

    async def _execute(self, request: op.Request[T], deadline: float) -> T:
        self._check()
        size = len(request.fields)
        if self._pending >= 64 or self._pending_bytes + size > 32 << 20:
            raise BufferError("Extend pending queue request limit exceeded")
        self._pending += 1
        self._pending_bytes += size
        try:
            return await self._cache.execute(request, deadline)
        finally:
            self._pending -= 1
            self._pending_bytes -= size

    async def _offer(self, operation: str, value: V, ttl: int) -> int | None:
        self._check_offer(value, ttl)
        if ttl and not self._expiry:
            raise OperationNotSupportedError("Queue expiry requires a verified QueueOffer v2 deployment")
        deadline = self._deadline()
        data = self._conn._codec.serialize(value)
        return await self._execute(wire.offer(self.name, operation == "OfferHead", data, ttl), deadline)

    async def _read(self, operation: str) -> V | None:
        request = wire.read(self.name, operation.endswith("Tail"), operation.startswith("Poll"))
        data = await self._execute(request, self._deadline())
        if data is None:
            return None
        value: object = self._conn._codec.deserialize(data)
        if value is None:
            raise ValueError("Unexpected null queue element")
        return cast(V, value)

    async def is_ready(self) -> bool:
        self._check()
        raise OperationNotSupportedError("Queue readiness is unavailable on NamedCache 10")

    async def size(self) -> int:
        return await self._execute(op.Request(op.SIZE, b"", op.size), self._deadline())

    async def is_empty(self) -> bool:
        return await self.size() == 0

    async def clear(self) -> None:
        await self._execute(op.Request(op.CLEAR, b"", op.ack), self._deadline())


class _Deque(_Queue[V], NamedDeque[V]):
    """Use the same cache, with NamedDeque providing the other end operations."""
