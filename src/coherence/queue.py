# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Non-blocking named queues over Coherence QueueService v1."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Generic, TypeVar, cast

from google.protobuf.wrappers_pb2 import BoolValue, BytesValue, Int32Value

from . import queue_service_messages_v1_pb2 as pb
from ._messaging import Stream, timeout, unpack
from .common_messages_v1_pb2 import OptionalValue

if TYPE_CHECKING:
    from .client import Session

V = TypeVar("V")


class NamedQueue(Generic[V]):
    """A FIFO or paged queue obtained from a Session.

    The session shares one live handle per name. Releasing that handle
    affects all its local users. Destruction removes the remote queue.
    """

    def __init__(self, owner: _Queues, stream: Stream, name: str, identifier: int, kind: pb.NamedQueueType):
        self._owner = owner
        self._stream = stream
        self._name = name
        self._id = identifier
        self._kind = kind
        self._released = False
        self._destroyed = False
        self._destroying = False

    @property
    def name(self) -> str:
        """The queue name in this session's scope."""
        return self._name

    @property
    def paged(self) -> bool:
        """Whether this handle uses a paged queue."""
        return self._kind == pb.PagedQueue

    @property
    def destroyed(self) -> bool:
        """Whether destruction was confirmed locally or by the proxy."""
        return self._destroyed

    @property
    def released(self) -> bool:
        """Whether this handle has been retired locally."""
        return self._released

    @property
    def active(self) -> bool:
        """Whether this handle can start a new operation."""
        return not (self._released or self._destroyed or self._destroying or self._stream.closed)

    def _check(self) -> None:
        if not self.active:
            raise RuntimeError(f"Queue {self.name!r} is no longer active")

    async def _offer(self, operation: str, value: V) -> bool:
        self._check()
        if value is None:
            raise ValueError("Queues cannot contain None")
        data = self._stream.session._serializer.serialize(value)
        result = await self._stream.call(operation, self._id, BytesValue(value=data))
        return bool(unpack(result.message, pb.QueueOfferResult()).succeeded)

    async def _read(self, operation: str) -> V | None:
        self._check()
        result = await self._stream.call(operation, self._id)
        row = unpack(result.message, OptionalValue())
        if not row.present:
            return None
        value: object = self._stream.session._serializer.deserialize(row.value)
        if value is None:
            raise ValueError("Unexpected null queue element")
        return cast(V, value)

    async def offer(self, value: V) -> bool:
        """Append a non-null element. Return False if the queue rejected it."""
        return await self._offer("OfferTail", value)

    async def peek(self) -> V | None:
        """Read the head without removing it, or return None when empty."""
        return await self._read("PeekHead")

    async def poll(self) -> V | None:
        """Remove and return the head, or return None when empty."""
        return await self._read("PollHead")

    async def size(self) -> int:
        """Return the number of elements."""
        self._check()
        result = await self._stream.call("Size", self._id)
        return int(unpack(result.message, Int32Value()).value)

    async def is_empty(self) -> bool:
        """Return whether the queue is empty."""
        self._check()
        result = await self._stream.call("IsEmpty", self._id)
        return bool(unpack(result.message, BoolValue()).value)

    async def clear(self) -> None:
        """Remove all elements while keeping the queue usable."""
        self._check()
        await self._stream.call("Clear", self._id)

    async def release(self) -> None:
        """Retire this local handle without removing any remote data."""
        if self.active:
            self._owner.retire(self)

    async def destroy(self) -> None:
        """Destroy the remote queue and await the matching acknowledgement."""
        async with asyncio.timeout(timeout(self._stream.session)), self._owner.lock:
            self._check()
            self._destroying = True
            try:
                await self._stream.call("Destroy", self._id)
            except (asyncio.CancelledError, TimeoutError):
                # The remote outcome is unknown. Do not reuse this handle.
                self._owner.interrupted_destroy(self)
                raise
            else:
                self._owner.retire(self, destroyed=True)
            finally:
                self._destroying = False


class NamedDeque(NamedQueue[V]):
    """A double-ended queue. The inherited FIFO operations use the same data."""

    async def offer_head(self, value: V) -> bool:
        """Prepend a non-null element, returning whether it was accepted."""
        return await self._offer("OfferHead", value)

    async def offer_tail(self, value: V) -> bool:
        """Append an element, equivalent to offer."""
        return await self.offer(value)

    async def peek_head(self) -> V | None:
        """Inspect the first element, equivalent to peek."""
        return await self.peek()

    async def peek_tail(self) -> V | None:
        """Read the last element without removing it, or None when empty."""
        return await self._read("PeekTail")

    async def poll_head(self) -> V | None:
        """Remove the first element, equivalent to poll."""
        return await self.poll()

    async def poll_tail(self) -> V | None:
        """Remove the last element, or return None when empty."""
        return await self._read("PollTail")


class _Queues:
    """Resolve names once per stream and fence stale queue IDs."""

    def __init__(self, session: Session):
        self._session = session
        self.lock = asyncio.Lock()
        self._handles: dict[str, NamedQueue] = {}
        self._bindings: dict[Stream, _Bindings] = {}

    async def get(self, name: str, kind: pb.NamedQueueType) -> NamedQueue:
        from .client import OperationNotSupportedError

        if not isinstance(name, str) or not name.strip():
            raise ValueError("A queue name is required")
        if self._session.format != "json":
            raise OperationNotSupportedError("Queues require a JSON session")
        async with asyncio.timeout(timeout(self._session)), self.lock:
            current = self._handles.get(name)
            if current is not None:
                if current._kind != kind:
                    raise ValueError(f"Conflicting queue kind for {name!r}")
                return current
            stream = await self._session._messaging.open("QueueService")
            if stream not in self._bindings:
                self._bindings[stream] = _Bindings(self, stream)
            return await self._bindings[stream].ensure(name, kind)

    def interrupted_destroy(self, handle: NamedQueue) -> None:
        if self._handles.get(handle.name) is handle:
            self._bindings[handle._stream].retired.add(handle._id)
            self.retire(handle)

    def retire(self, handle: NamedQueue, destroyed: bool = False) -> None:
        if destroyed:
            handle._destroyed = True
        elif not handle.destroyed:
            handle._released = True
        if self._handles.get(handle.name) is handle:
            del self._handles[handle.name]
            binding = self._bindings[handle._stream]
            binding.handles.pop(handle._id)
            if destroyed:
                binding.kinds.pop(handle.name, None)
            binding.drain_if_unused()


class _Bindings:
    """The proxy maintains its own name-to-ID and kind mappings per stream."""

    def __init__(self, owner: _Queues, stream: Stream):
        self.owner = owner
        self.stream = stream
        self.handles: dict[int, NamedQueue] = {}
        self.kinds: dict[str, pb.NamedQueueType] = {}
        self.retired: set[int] = set()
        self.opening = False
        self.detached = False
        stream.on_event = self._event
        stream.on_close = self._reset

    async def ensure(self, name: str, kind: pb.NamedQueueType) -> NamedQueue:
        if self.kinds.get(name, kind) != kind:
            raise ValueError(f"Conflicting queue kind for {name!r}")
        request = pb.EnsureQueueRequest(queue=name, type=kind)
        self.opening = True
        try:
            result = await self.stream.call("EnsureQueue", body=request)
            identifier = result.queueId
            if self.stream.closed or identifier <= 0 or identifier in self.retired or identifier in self.handles:
                raise ConnectionError(f"Invalid or retired proxy ID for queue {name!r}")
            cls = NamedDeque if kind == pb.Deque else NamedQueue
            handle: NamedQueue = cls(self.owner, self.stream, name, identifier, kind)
            self.owner._handles[name] = self.handles[identifier] = handle
            self.kinds[name] = kind
            return handle
        except (asyncio.CancelledError, TimeoutError):
            # The proxy might already have assigned a kind to this name.
            self.detached = True
            raise
        finally:
            self.opening = False
            self.drain_if_unused()

    def _event(self, event: pb.NamedQueueResponse) -> None:
        if event.type != pb.Destroyed:
            return
        # After a peer destroy the old proxy may keep returning the retired
        # ID. Never send another destroy or disturb the other names on it.
        self.retired.add(event.queueId)
        handle = self.handles.get(event.queueId)
        if handle is not None:
            self.owner.retire(handle, destroyed=True)
        else:
            self.drain_if_unused()

    def drain_if_unused(self) -> None:
        if self.retired or self.detached:
            self.stream.detach(drain=not self.handles and not self.opening)

    def _reset(self) -> None:
        self.owner._bindings.pop(self.stream, None)
        for handle in self.handles.values():
            handle._released = True
            del self.owner._handles[handle.name]
        self.handles.clear()
