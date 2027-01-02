# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Named topics, channel-ordered publishing and explicit subscriber commits over TopicService v1."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Generic, TypeVar

from google.protobuf.empty_pb2 import Empty
from google.protobuf.wrappers_pb2 import BoolValue, Int32Value, StringValue

from . import topic_service_messages_v1_pb2 as pb
from ._messaging import _MAX_BYTES, LifecycleListeners, Stream, pack, timeout, unpack
from .common_messages_v1_pb2 import CollectionOfInt32, CollectionOfStringValues

if TYPE_CHECKING:
    from .client import Session

V = TypeVar("V")


@dataclass(frozen=True)
class TopicPosition:
    """An offset in a page on one topic channel."""

    page: int
    offset: int


@dataclass(frozen=True)
class SeekResult:
    """The server's actual seek position and next head on one channel."""

    channel: int
    seeked_to: TopicPosition
    head: TopicPosition


class TopicLifecycleEvent(Enum):
    """Terminal notifications for one topic handle."""

    RELEASED = "topic_released"
    DESTROYED = "topic_destroyed"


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


def _wire_position(value: TopicPosition) -> pb.TopicPosition:
    if (
        not isinstance(value, TopicPosition)
        or type(value.page) is not int
        or not -(1 << 63) <= value.page < 1 << 63
        or type(value.offset) is not int
        or not -(1 << 31) <= value.offset < 1 << 31
    ):
        raise ValueError("Expected a TopicPosition with a signed 64-bit page and 32-bit offset")
    return pb.TopicPosition(position=pack(pb.PagedPosition(page=value.page, offset=value.offset)))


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
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A topic name is required")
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
        self._listeners = LifecycleListeners(TopicLifecycleEvent, name)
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

    def on(self, event: TopicLifecycleEvent, callback: Callable[[str], None]) -> None:
        """Schedule a synchronous callback with the name when this topic retires."""
        self._check()
        self._listeners.on(event, callback)

    def off(self, event: TopicLifecycleEvent, callback: Callable[[str], None]) -> None:
        """Detach a listener. Already scheduled callbacks may still run."""
        self._listeners.off(event, callback)

    def _event(self, event: pb.TopicServiceResponse, topic_id: int | None = None) -> None:
        expected = self._id if topic_id is None else topic_id
        if expected and expected != event.proxyId:
            return
        if event.message.Is(pb.NamedTopicEvent.DESCRIPTOR):
            if unpack(event.message, pb.NamedTopicEvent()).type == pb.TopicDestroyed:
                self._retire(destroyed=True)
                # An unsolicited event can precede the destroy acknowledgement.
                self._stream.detach(drain=True)

    def _retire(self, destroyed: bool = False) -> None:
        if self._released or self._destroyed:
            return
        if destroyed:
            self._destroyed = True
        else:
            self._released = True
        self._listeners.emit(TopicLifecycleEvent.DESTROYED if destroyed else TopicLifecycleEvent.RELEASED, final=True)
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
            # A child stream has a different topic proxy from the main stream.
            topic_id = result.proxyId
            stream.on_event = lambda event: self._event(event, topic_id)
            yield stream
        except BaseException:
            stream.close()
            raise
        finally:
            self._opening.discard(stream)

    async def ensure_subscriber_group(self, group: str) -> None:
        """Create a durable group before messages are published."""
        self._check()
        _check_group(group)
        request = pb.EnsureSubscriberGroupRequest(subscriberGroup=group)
        result = await self._stream.call("EnsureSubscriberGroup", self._id, request)
        unpack(result.message, Empty())

    async def get_subscriber_groups(self) -> frozenset[str]:
        """Return the durable group names."""
        self._check()
        result = await self._stream.call("GetSubscriberGroups", body=StringValue(value=self.name))
        return frozenset(unpack(result.message, CollectionOfStringValues()).values)

    async def get_channel_count(self) -> int:
        """Ask TopicService for the current number of channels."""
        self._check()
        result = await self._stream.call("GetChannelCount", body=StringValue(value=self.name))
        count = int(unpack(result.message, Int32Value()).value)
        if count <= 0:
            raise ValueError("Invalid topic channel count")
        return count

    async def get_remaining_messages(self, group: str, channels: Collection[int] = ()) -> int:
        """Count uncommitted messages for a durable group. An empty collection selects all channels."""
        self._check()
        _check_group(group)
        request = pb.GetRemainingMessagesRequest(subscriberGroup=group, channels=_channels(channels))
        result = await self._stream.call("GetRemainingMessages", self._id, request)
        count = int(unpack(result.message, Int32Value()).value)
        if count < 0:
            raise ValueError("Invalid remaining message count")
        return count

    async def destroy_subscriber_group(self, group: str) -> None:
        """Delete the group and its retention state for all clients."""
        self._check()
        _check_group(group)
        result = await self._stream.call("DestroySubscriberGroup", self._id, StringValue(value=group))
        unpack(result.message, Empty())
        for child in self._children.copy():
            if isinstance(child, Subscriber) and child.group == group:
                child._stream.close()

    async def create_subscriber(self, group: str | None = None, *, complete_on_empty: bool = False) -> Subscriber[V]:
        """Open a simple subscriber. Omit group for an anonymous subscription."""
        if group is not None:
            _check_group(group)
        if type(complete_on_empty) is not bool:
            raise TypeError("complete_on_empty must be a boolean")
        async with asyncio.timeout(timeout(self._session)), self._child_stream() as stream:
            request = pb.EnsureSimpleSubscriberRequest(topic=self.name, completeOnEmpty=complete_on_empty)
            if group is not None:
                request.subscriberGroup = group
            reply = await stream.call("EnsureSimpleSubscriber", body=request)
            result = unpack(reply.message, pb.EnsureSubscriberResponse())
            self._check()
            if not result.proxyId or stream.closed:
                raise ConnectionError("Invalid subscriber proxy")
            return Subscriber(self, stream, result.proxyId, group, complete_on_empty)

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
        self._topic_event = stream.on_event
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
        if self._topic_event is not None and event.message.Is(pb.NamedTopicEvent.DESCRIPTOR):
            self._topic_event(event)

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
    if type(channel) is not int or not 0 <= channel < 1 << 31:
        raise ValueError("Expected a non-negative 32-bit channel number")


def _channels(channels: Collection[int]) -> tuple[int, ...]:
    if not isinstance(channels, Collection) or isinstance(channels, (str, bytes, bytearray)):
        raise ValueError("Expected a collection of channels")
    values = tuple(channels)
    for channel in values:
        _check_channel(channel)
    if len(set(values)) != len(values):
        raise ValueError("Repeated channel number")
    return values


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


def _check_group(group: str) -> None:
    if not isinstance(group, str) or not group.strip():
        raise ValueError("A subscriber group name is required")


@dataclass(frozen=True)
class TopicElement(Generic[V]):
    """A delivered value with its channel, exact position and UTC timestamp."""

    value: V
    channel: int
    position: TopicPosition
    timestamp: datetime
    _receipt: tuple[object, int, TopicPosition] = field(repr=False, compare=False)


class CommitStatus(Enum):
    """Server acknowledgement of a position commit."""

    COMMITTED = pb.Committed
    ALREADY_COMMITTED = pb.AlreadyCommitted
    REJECTED = pb.Rejected
    UNOWNED = pb.Unowned
    NOTHING_TO_COMMIT = pb.NothingToCommit


@dataclass(frozen=True)
class CommitResult:
    """Preserves the proxy status, optional position, group head and error."""

    status: CommitStatus
    channel: int
    position: TopicPosition | None
    head: TopicPosition | None
    error: str | None

    @property
    def successful(self) -> bool:
        """True for an acknowledged or already committed position without an error."""
        return self.error is None and self.status in (CommitStatus.COMMITTED, CommitStatus.ALREADY_COMMITTED)


class Subscriber(_Child, Generic[V]):
    """A simple subscriber. Receiving an element never commits it."""

    def __init__(
        self, parent: NamedTopic[V], stream: Stream, identifier: int, group: str | None, complete_on_empty: bool
    ):
        super().__init__(parent, stream, identifier, "DestroySubscriber")
        self._complete_on_empty = complete_on_empty
        self._wake = asyncio.Event()
        self._group = group
        self._token = object()
        self._channel_tokens: dict[int, object] = {}
        self._receiving = False

    def _retire(self) -> None:
        self._wake.set()
        super()._retire()

    @property
    def group(self) -> str | None:
        """Durable group name, or None for an anonymous subscription."""
        return self._group

    def _event(self, event: pb.TopicServiceResponse) -> None:
        if event.proxyId == self._id and event.message.Is(pb.SubscriberEvent.DESCRIPTOR):
            state = unpack(event.message, pb.SubscriberEvent()).type
            if state in (pb.SubscriberChannelAllocation, pb.SubscriberChannelPopulated):
                self._wake.set()
            elif state in (
                pb.SubscriberGroupDestroyed,
                pb.SubscriberUnsubscribed,
                pb.SubscriberDestroyed,
                pb.SubscriberReleased,
                pb.SubscriberDisconnected,
            ):
                if not self._closing:
                    self._stream.close()
        else:
            super()._event(event)

    async def heartbeat(self) -> None:
        """Send an explicit subscriber heartbeat and await acknowledgement."""
        self._check()
        result = await self._stream.call("SubscriberHeartbeat", self._id, BoolValue(value=False))
        unpack(result.message, Empty())

    async def get_owned_channels(self) -> frozenset[int]:
        """Return a snapshot of the current assignment. Ownership can change."""
        self._check()
        reply = await self._stream.call("GetOwnedChannels", self._id)
        return frozenset(_channels(unpack(reply.message, CollectionOfInt32()).values))

    async def get_heads(self, channels: Collection[int] | None = None) -> dict[int, TopicPosition]:
        """Return heads for selected channels, defaulting to a snapshot of owned channels."""
        self._check()
        async with asyncio.timeout(timeout(self._stream.session)):
            # An empty wire list may produce no heads, even when we own channels.
            selected = await self.get_owned_channels() if channels is None else _channels(channels)
            if not selected:
                return {}
            request = CollectionOfInt32(values=selected)
            reply = await self._stream.call("GetSubscriberHeads", self._id, request)
            heads = self._positions(unpack(reply.message, pb.MapOfChannelAndPosition()))
            if not heads.keys() <= set(selected):
                raise ValueError("Unrequested subscriber head")
            return heads

    async def get_last_committed(self) -> dict[int, TopicPosition]:
        """Return the last committed positions reported by the subscriber."""
        self._check()
        # The v1 request name has one 't' in Commited.
        reply = await self._stream.call("GetLastCommited", self._id)
        return self._positions(unpack(reply.message, pb.MapOfChannelAndPosition()))

    @staticmethod
    def _positions(reply: pb.MapOfChannelAndPosition) -> dict[int, TopicPosition]:
        result = {}
        for channel, position in reply.positions.items():
            _check_channel(channel)
            result[channel] = _position(position)
        return result

    async def is_position_committed(self, channel: int, position: TopicPosition) -> bool:
        """Ask the service whether this channel position has been committed."""
        self._check()
        _check_channel(channel)
        request = pb.ChannelAndPosition(channel=channel, position=_wire_position(position))
        result = await self._stream.call("IsPositionCommitted", self._id, request)
        return bool(unpack(result.message, BoolValue()).value)

    @asynccontextmanager
    async def _position_change(self) -> AsyncIterator[None]:
        # Include waiting behind a receive or earlier change in the caller's deadline.
        async with asyncio.timeout(timeout(self._stream.session)), self._operations:
            self._check()
            try:
                yield
            except (asyncio.CancelledError, TimeoutError):
                # Once dispatched, a late change could race the next receive.
                self._stream.close()
                raise

    async def seek(self, channel: int, position: TopicPosition) -> SeekResult:
        """Seek one channel. The server may clamp the requested position."""
        self._check()
        _check_channel(channel)
        request = pb.SeekRequest(byPosition=pb.MapOfChannelAndPosition(positions={channel: _wire_position(position)}))
        async with self._position_change():
            result = await self._stream.call("SeekSubscriber", self._id, request)
            positions = unpack(result.message, pb.SeekResponse()).positions
            if len(positions) != 1 or channel not in positions:
                raise ValueError("Mismatched seek response")
            pair = positions[channel]
            changed = SeekResult(channel, _position(pair.seekedTo), _position(pair.head))
            self._channel_tokens[channel] = object()
            return changed

    async def receive(self) -> TopicElement[V] | None:
        """Receive one element or None for an empty non-blocking read."""
        rows = await self.receive_many(1)
        return rows[0] if rows else None

    async def receive_many(self, max_messages: int) -> tuple[TopicElement[V], ...]:
        """Read up to max_messages. Cancelling a dispatched receive retires this subscriber."""
        return await self._receive(max_messages, self._complete_on_empty)

    async def receive_wait(self, max_messages: int = 1) -> tuple[TopicElement[V], ...]:
        """Wait for a nonempty batch within one request timeout, even on a non-blocking subscriber."""
        return await self._receive(max_messages, False)

    async def _receive(self, max_messages: int, complete_on_empty: bool) -> tuple[TopicElement[V], ...]:
        if type(max_messages) is not int or not 1 <= max_messages <= 2**31 - 1:
            raise ValueError("Expected a positive 32-bit message count")
        self._check()
        async with asyncio.timeout(timeout(self._stream.session)), self._operations:
            self._check()
            self._receiving = True
            try:
                request = pb.SimpleReceiveRequest(maxMessages=max_messages)
                # Simple subscribers can finish an empty read regardless of
                # completeOnEmpty. Wait only after a confirmed empty response.
                delay = 0.025
                while True:
                    self._wake.clear()
                    result = await self._stream.call("SimpleReceive", self._id, request)
                    received = unpack(result.message, pb.SimpleReceiveResponse())
                    if received.status == pb.ReceiveSuccess:
                        if len(received.values) > max_messages:
                            raise ValueError("Too many received values")
                        if received.values:
                            return tuple(self._element(row) for row in received.values)
                    elif received.status != pb.ChannelExhausted or received.values:
                        raise RuntimeError(f"Receive failed with status {received.status}")
                    if complete_on_empty:
                        return ()
                    # Older proxies do not always send a populated event.
                    try:
                        await asyncio.wait_for(self._wake.wait(), delay)
                    except TimeoutError:
                        delay = min(delay * 2, 0.5)
            except BaseException:
                # There is no per-request wire cancellation. Closing the private
                # stream prevents a late receive consuming the next delivery.
                self._stream.close()
                raise
            finally:
                self._receiving = False

    def _element(self, row: pb.TopicElement) -> TopicElement[V]:
        _check_channel(row.channel)
        if not row.HasField("timestamp"):
            raise ValueError("Missing delivery timestamp")
        position = _position(row.position)
        value: V = self._stream.session._serializer.deserialize(row.value)
        if value is None:
            raise ValueError("Unexpected null topic value")
        timestamp = row.timestamp.ToDatetime(tzinfo=timezone.utc)
        token = self._channel_tokens.get(row.channel, self._token)
        return TopicElement(value, row.channel, position, timestamp, (token, row.channel, position))

    def _validate_receipt(self, element: TopicElement[V]) -> None:
        if not isinstance(element, TopicElement) or element._receipt != (
            self._channel_tokens.get(element.channel, self._token),
            element.channel,
            element.position,
        ):
            raise ValueError("Expected an element received by this subscriber after its last seek")

    async def commit(self, element: TopicElement[V]) -> CommitResult:
        """Explicitly commit a position delivered by this subscriber on its channel."""
        self._check()
        self._validate_receipt(element)
        _check_channel(element.channel)
        request = pb.ChannelAndPosition(channel=element.channel, position=_wire_position(element.position))
        async with self._position_change():
            self._validate_receipt(element)
            result = await self._stream.call("CommitPosition", self._id, request)
        reply = unpack(result.message, pb.CommitResponse())
        status = CommitStatus(reply.status)
        at = _position(reply.position) if reply.HasField("position") else None
        if status in (CommitStatus.COMMITTED, CommitStatus.ALREADY_COMMITTED) and (
            reply.channel != element.channel or at != element.position
        ):
            raise ValueError("Mismatched commit acknowledgement")
        return CommitResult(
            status,
            reply.channel,
            at,
            _position(reply.head) if reply.HasField("head") else None,
            reply.error.message if reply.HasField("error") else None,
        )

    async def close(self) -> None:
        """Close this subscriber without implicitly committing or deleting its group."""
        if self._receiving:
            self._stream.close()
        else:
            await super().close()
