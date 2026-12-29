# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Named topics and channel-ordered publishing over TopicService v1."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, TypeVar

from google.protobuf.empty_pb2 import Empty
from google.protobuf.wrappers_pb2 import Int32Value, StringValue

from . import topic_service_messages_v1_pb2 as pb
from ._messaging import _MAX_BYTES, Stream, timeout, unpack

if TYPE_CHECKING:
    from .client import Session

V = TypeVar("V")


@dataclass(frozen=True)
class TopicPosition:
    """An offset in a page on one topic channel."""

    page: int
    offset: int


@dataclass(frozen=True)
class PublishStatus:
    """A position or error for one reported element in submission order."""

    position: TopicPosition | None
    error: str | None


@dataclass(frozen=True)
class PublishResult:
    """The proxy's acknowledgement. A partial result covers only the reported prefix."""

    channel: int
    submitted_count: int
    accepted_count: int
    remaining_capacity: int
    topic_full: bool
    statuses: tuple[PublishStatus, ...]

    @property
    def successful(self) -> bool:
        """True only if every submitted element has an acknowledged position."""
        return (
            not self.topic_full
            and self.submitted_count == self.accepted_count
            and all(status.position is not None for status in self.statuses)
        )


def _position(value: pb.TopicPosition) -> TopicPosition:
    paged = unpack(value.position, pb.PagedPosition())
    return TopicPosition(paged.page, paged.offset)


def _acknowledge(result: pb.PublishResult, channel: int, count: int) -> PublishResult:
    if result.channel != channel or result.status not in (pb.Success, pb.TopicFull):
        raise ValueError("Unexpected publish channel or status")
    if not 0 <= result.acceptedCount <= count or result.acceptedCount != len(result.valueStatus):
        raise ValueError("Invalid publish count")
    statuses = []
    for row in result.valueStatus:
        if row.HasField("error"):
            statuses.append(PublishStatus(None, row.error.message))
        elif row.HasField("position"):
            statuses.append(PublishStatus(_position(row.position), None))
        else:
            raise ValueError("Missing publish status")
    return PublishResult(
        channel, count, result.acceptedCount, result.remainingCapacity, result.status == pb.TopicFull, tuple(statuses)
    )


class _Topics:
    def __init__(self, session: Session):
        self.session = session
        self.lock = asyncio.Lock()
        self.handles: dict[str, NamedTopic] = {}

    async def get(self, name: str) -> NamedTopic:
        from .client import OperationNotSupportedError

        if not isinstance(name, str) or not name.strip():
            raise ValueError("A topic name is required")
        if self.session.format != "json":
            raise OperationNotSupportedError("Topics require a JSON session")
        async with asyncio.timeout(timeout(self.session)), self.lock:
            if name in self.handles:
                return self.handles[name]
            stream = await self.session._messaging.open("TopicService", independent=True)
            handle: NamedTopic = NamedTopic(self, stream, name)
            try:
                result = await stream.call("EnsureTopic", body=pb.EnsureTopicRequest(topic=name))
                handle._check()
                if not result.proxyId:
                    raise ValueError("Missing topic proxy ID")
                handle._id = result.proxyId
                self.handles[name] = handle
                return handle
            except BaseException:
                stream.close()
                raise


class NamedTopic(Generic[V]):
    """A session-scoped topic. Closing a child leaves sibling handles usable."""

    def __init__(self, owner: _Topics, stream: Stream, name: str):
        self._owner = owner
        self._session = owner.session
        self._stream = stream
        self._id = 0
        self._name = name
        self._released = False
        self._destroying = False
        self._destroyed = False
        self._children: set[_Child] = set()
        self._opening: set[Stream] = set()
        stream.on_close = self._retire
        stream.on_event = self._event

    @property
    def name(self) -> str:
        """The name used to obtain this topic."""
        return self._name

    @property
    def active(self) -> bool:
        """Whether this handle accepts new work."""
        return not (self._released or self._destroying or self._destroyed)

    @property
    def released(self) -> bool:
        """Whether the topic handle was retired locally."""
        return self._released

    @property
    def destroyed(self) -> bool:
        """Whether remote topic destruction was confirmed."""
        return self._destroyed

    def _check(self) -> None:
        if not self.active:
            raise RuntimeError(f"Topic {self.name!r} is no longer active")

    def _event(self, event: pb.TopicServiceResponse) -> None:
        if event.message.Is(pb.NamedTopicEvent.DESCRIPTOR):
            if unpack(event.message, pb.NamedTopicEvent()).type == pb.TopicDestroyed:
                self._retire(destroyed=True)
                # An unsolicited event can precede the destroy acknowledgement.
                self._stream.detach(drain=True)

    def _retire(self, destroyed: bool = False) -> None:
        if destroyed:
            self._destroyed = True
        elif not self._destroyed:
            self._released = True
        if self._owner.handles.get(self.name) is self:
            del self._owner.handles[self.name]
        for stream in self._opening:
            stream.close()
        # The close callback removes the child from this set.
        for child in self._children.copy():
            child._stream.close()

    @asynccontextmanager
    async def _child_stream(self) -> AsyncIterator[Stream]:
        # A blocked receive or abandoned child allocation must be cancellable
        # without cancelling another publisher or subscriber on this topic.
        self._check()
        stream = self._session._messaging.child("TopicService")
        self._opening.add(stream)
        try:
            await stream.ready()
            self._check()
            result = await stream.call("EnsureTopic", body=pb.EnsureTopicRequest(topic=self.name))
            self._check()
            if not result.proxyId or stream.closed:
                raise ConnectionError("Invalid child topic proxy")
            yield stream
        except BaseException:
            stream.close()
            raise
        finally:
            self._opening.discard(stream)

    async def create_publisher(self, *, channel: int = 0) -> Publisher[V]:
        """Open an independent publisher with a fixed default channel."""
        _check_channel(channel)
        async with asyncio.timeout(timeout(self._session)), self._child_stream() as stream:
            request = pb.EnsurePublisherRequest(topic=self.name)
            reply = await stream.call("EnsurePublisher", body=request)
            result = unpack(reply.message, pb.EnsurePublisherResponse())
            self._check()
            if not result.proxyId or result.channelCount <= 0 or stream.closed:
                raise ConnectionError("Invalid publisher proxy")
            if channel >= result.channelCount:
                raise ValueError("Channel outside publisher range")
            return Publisher(self, stream, result, channel)

    async def release(self) -> None:
        """Close local proxies and their children without destroying the topic."""
        async with asyncio.timeout(timeout(self._session)):
            await self._owner.lock.acquire()
            try:
                self._stream.close()
            finally:
                self._owner.lock.release()

    async def destroy(self) -> None:
        """Destroy the named topic for all clients and await the terminal response."""
        async with asyncio.timeout(timeout(self._session)), self._owner.lock:
            self._check()
            self._destroying = True
            try:
                response = await self._stream.call("DestroyTopic", body=StringValue(value=self.name))
                unpack(response.message, Empty())
                self._retire(destroyed=True)
            finally:
                self._stream.close()
                self._destroying = False


class _Child:
    def __init__(self, parent: NamedTopic, stream: Stream, identifier: int, close_op: str):
        self._parent = parent
        self._stream = stream
        self._id = identifier
        self._close_op = close_op
        self._closing = False
        self._close_lock = asyncio.Lock()
        self._operations = asyncio.Lock()
        parent._children.add(self)
        stream.on_close = self._retire
        stream.on_event = self._event

    @property
    def closed(self) -> bool:
        """Whether the proxy has been retired."""
        return self._stream.closed

    def _retire(self) -> None:
        self._parent._children.discard(self)

    def _check(self) -> None:
        self._parent._check()
        if self.closed or self._closing:
            raise RuntimeError("Topic child is closed")

    def _event(self, event: pb.TopicServiceResponse) -> None:
        if event.message.Is(pb.NamedTopicEvent.DESCRIPTOR):
            self._parent._event(event)

    async def close(self) -> None:
        """Close this child, waiting for its proxy acknowledgement."""
        async with asyncio.timeout(timeout(self._stream.session)), self._close_lock:
            if self.closed:
                return
            self._closing = True
            try:
                async with self._operations:
                    result = await self._stream.call(self._close_op, body=Int32Value(value=self._id))
                    unpack(result.message, Empty())
            finally:
                self._stream.close()


def _check_channel(channel: int) -> None:
    if type(channel) is not int or channel < 0:
        raise ValueError("Expected a non-negative channel number")


class Publisher(_Child, Generic[V]):
    """A publisher with serialized calls. Inspect the returned acknowledgement before retrying."""

    def __init__(self, parent: NamedTopic[V], stream: Stream, info: pb.EnsurePublisherResponse, channel: int):
        super().__init__(parent, stream, info.proxyId, "DestroyPublisher")
        self._channel = channel
        self._channel_count = info.channelCount
        self._max_batch_size = info.maxBatchSize

    @property
    def channel_count(self) -> int:
        """Number of channels reported by the server."""
        return self._channel_count

    @property
    def max_batch_size(self) -> int:
        """Server's batch-size hint in bytes."""
        return self._max_batch_size

    def _event(self, event: pb.TopicServiceResponse) -> None:
        if event.proxyId == self._id and event.message.Is(pb.PublisherEvent.DESCRIPTOR):
            state = unpack(event.message, pb.PublisherEvent()).type
            if state in (pb.PublisherDestroyed, pb.PublisherReleased):
                self._closing = True
                self._stream.detach(drain=True)
        else:
            super()._event(event)

    async def publish(self, value: V, *, channel: int | None = None) -> PublishResult:
        """Publish one value, defaulting to this publisher's channel."""
        return await self.publish_many([value], channel=channel)

    async def publish_many(self, values: list[V] | tuple[V, ...], *, channel: int | None = None) -> PublishResult:
        """Publish one ordered batch. A full topic may accept only a prefix."""
        self._check()
        target = self._channel if channel is None else channel
        _check_channel(target)
        if target >= self.channel_count:
            raise ValueError("Channel outside publisher range")
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError("Provide a non-empty list or tuple of non-null values")
        async with asyncio.timeout(timeout(self._stream.session)), self._operations:
            self._check()
            codec = self._stream.session._serializer
            request = pb.PublishRequest(channel=target)
            size = 0
            for value in values:
                if value is None:
                    raise ValueError("Cannot publish None")
                data = codec.serialize(value)
                size += len(data)
                if size > _MAX_BYTES:
                    raise BufferError("Publish batch exceeds the messaging buffer limit")
                request.values.append(data)
            result = await self._stream.call("Publish", self._id, request)
            return _acknowledge(unpack(result.message, pb.PublishResult()), target, len(request.values))
