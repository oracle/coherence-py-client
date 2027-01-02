# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native POF implementation of the public topic, publisher and simple subscriber handles."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, TypeVar

from . import _extend_operations as op
from . import _extend_topic_wire as wire
from . import _pof as pof
from ._extend import _deadline
from ._extend_topic_channel import Channel, Profile
from ._extend_topic_navigation import Navigation
from ._extend_wire import ProtocolError, Response
from ._messaging import LifecycleListeners
from .topic import (
    CommitResult,
    CommitStatus,
    NamedTopic,
    Publisher,
    PublishResult,
    SeekResult,
    Subscriber,
    TopicElement,
    TopicLifecycleEvent,
    TopicPosition,
    _channels,
    _check_channel,
    _check_group,
)

if TYPE_CHECKING:
    from ._extend_client import ExtendSession

V = TypeVar("V")


class Topics(Profile):
    def __init__(self, owner: ExtendSession):
        super().__init__(owner)
        self.lock = asyncio.Lock()
        self.handles: dict[str, _Topic[Any]] = {}

    async def get(self, name: str) -> NamedTopic[Any]:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A topic name is required")
        deadline = self.deadline()
        async with asyncio.timeout_at(deadline):
            await self.lock.acquire()
        try:
            self.owner._require_open()
            if name not in self.handles:
                connection = await self.open(name, wire.TOPIC, None, deadline)
                self.handles[name] = _Topic(self, connection)
            return self.handles[name]
        finally:
            self.lock.release()

    async def close(self) -> None:
        handles = tuple(self.handles.values())
        await asyncio.gather(super().close(), *(t._finish() for t in handles))


def _destroyed(r: Response) -> None:
    if not op.flag(r):
        raise ProtocolError("Unconfirmed topic destruction")


class _Topic(NamedTopic[V]):
    def __init__(self, profile: Topics, conn: Channel):
        self._profile = profile
        self._conn = conn
        self._name = conn.name
        self._listeners = LifecycleListeners(TopicLifecycleEvent, self.name)
        self._destroyed = self._released = self._destroying = False
        self._channels: dict[Channel, str | None] = {}
        conn.on_retire = self._retire
        conn.on_destroyed = lambda: self._retire(True)
        conn.watch()

    def _retire(self, destroyed: bool = False) -> None:
        if self._released or self._destroyed:
            return
        self._released = not destroyed
        self._destroyed = destroyed
        if self._profile.handles.get(self.name) is self:
            del self._profile.handles[self.name]
        self._profile.cancel_children(self._conn)
        for channel in tuple(self._channels):
            channel.stop()
        self._listeners.emit(TopicLifecycleEvent.DESTROYED if destroyed else TopicLifecycleEvent.RELEASED, final=True)

    async def _finish(self) -> None:
        channels = tuple(self._channels)
        opening = tuple(task for task, parent in self._profile.pending.items() if parent is self._conn)
        self._conn.stop()
        await asyncio.gather(*opening, return_exceptions=True)
        await asyncio.gather(self._conn.finish(), *(ch.finish() for ch in channels))

    async def release(self) -> None:
        await self._finish()

    async def destroy(self) -> None:
        deadline = self._profile.deadline()
        async with asyncio.timeout_at(deadline):
            await self._profile.lock.acquire()
        try:
            self._check()
            self._destroying = True
            try:
                async with self._conn._admit(deadline):
                    self._conn.destroying = True
                    await self._conn.exchange(3, _destroyed, service=True, mutation=True)
                    self._retire(True)
            finally:
                await self._finish()
        finally:
            self._profile.lock.release()

    async def get_channel_count(self) -> int:
        self._check()
        return await self._conn.call(1, wire.channel_count, service=True)

    async def get_subscriber_groups(self) -> frozenset[str]:
        self._check()
        return await self._conn.call(6, wire.groups, service=True)

    async def get_remaining_messages(self, group: str, channels: Collection[int] = ()) -> int:
        self._check()
        _check_group(group)
        selected = _channels(channels)
        fields: wire.Fields = ((10, group),)
        if selected:
            fields += ((11, pof.Int32Array(selected)),)
        return await self._conn.call(1, wire.count, fields)

    async def ensure_subscriber_group(self, group: str) -> None:
        self._check()
        _check_group(group)
        await self._conn.call(2, op.ack, ((10, group),), mutation=True)

    async def destroy_subscriber_group(self, group: str) -> None:
        self._check()
        _check_group(group)
        await self._conn.call(3, op.ack, ((10, group),), mutation=True)
        members = [channel for channel, name in self._channels.items() if name == group]
        await asyncio.gather(*(channel.finish() for channel in members))

    async def _open_child(self, kind: int, group: str | None = None) -> Channel:
        self._check()
        channel = await self._profile.open(self.name, kind, group, self._profile.deadline(), self._conn)
        if not self.active:
            await channel.finish()
            raise ConnectionError("Topic retired during child acquisition")
        self._channels[channel] = group

        def unlink() -> None:
            self._channels.pop(channel, None)

        channel.on_retire = unlink
        return channel

    async def create_publisher(self, *, channel: int = 0) -> Publisher[V]:
        _check_channel(channel)
        conn = await self._open_child(wire.PUBLISHER)
        if channel >= conn.info.channels:
            await conn.finish()
            raise ValueError("Channel outside publisher range")
        return _Publisher(self, conn, channel)

    async def create_subscriber(self, group: str | None = None, *, complete_on_empty: bool = False) -> Subscriber[V]:
        if group is not None:
            _check_group(group)
        if type(complete_on_empty) is not bool:
            raise TypeError("complete_on_empty must be a boolean")
        conn = await self._open_child(wire.SUBSCRIBER, group)
        return _Subscriber(self, conn, group, complete_on_empty)


class _Publisher(Publisher[V]):
    def __init__(self, parent: _Topic[V], conn: Channel, channel: int):
        self._parent = parent
        self._conn = conn
        self._closing = False
        self._channel = channel
        self._channel_count = conn.info.channels
        self._max_batch_size = conn.info.batch_bytes
        conn.watch()

    @property
    def closed(self) -> bool:
        return self._conn.closed

    async def close(self) -> None:
        await self._conn.finish()

    async def publish_many(self, values: list[V] | tuple[V, ...], *, channel: int | None = None) -> PublishResult:
        self._check()
        target = self._channel if channel is None else channel
        _check_channel(target)
        if target >= self.channel_count:
            raise ValueError("Channel outside publisher range")
        if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= wire.LIMIT:
            raise ValueError("Expected a nonempty bounded batch")
        async with self._conn._admit():
            self._check()
            batch = []
            remaining = min(self.max_batch_size, pof._MAX_BYTES)
            for value in tuple(values):
                if value is None:
                    raise ValueError("Cannot publish None")
                data = self._conn._codec.serialize(value)
                remaining -= len(data)
                if remaining < 0:
                    raise BufferError("Publish batch exceeds byte budget")
                batch.append(pof.Binary(data))
            fields = ((10, pof.Int32(target)), (11, pof.UniformCollection(pof.Binary, tuple(batch))))
            return await self._conn.exchange(7, lambda r: wire.published(r, target, len(batch)), fields, mutation=True)


class _Subscriber(Subscriber[V]):
    def __init__(self, parent: _Topic[V], conn: Channel, group: str | None, complete_on_empty: bool):
        self._parent = parent
        endpoint = parent._profile.owner.options.extend
        self._verified_seek = endpoint is not None and endpoint.verified_topic_seek
        self._conn = conn
        self._group = group
        self._complete_on_empty = complete_on_empty
        self._closing = False
        self._operations = asyncio.Lock()
        self._wake = asyncio.Event()
        self._receipts: dict[tuple[int, TopicPosition], object] = {}
        self._allocation = 0
        conn.on_retire = lambda: self._ended(parent)
        conn.on_assignment = self._assignment
        conn.watch()

    def _ended(self, parent: _Topic[V]) -> None:
        self._receipts.clear()
        self._wake.set()
        parent._channels.pop(self._conn, None)

    @property
    def closed(self) -> bool:
        return self._conn.closed

    async def close(self) -> None:
        await self._conn.finish()

    def _restrict(self, assigned: frozenset[int]) -> None:
        if self.group is not None:
            for key in tuple(self._receipts):
                if key[0] not in assigned:
                    del self._receipts[key]

    def _assignment(self, ordinal: int, assigned: frozenset[int]) -> None:
        if ordinal in (1, 2, 8):
            self._allocation += 1
        if ordinal == 1:
            self._restrict(assigned)
        elif ordinal in (2, 8):
            # The storage connector can disconnect without a TCP disconnect.
            self._receipts.clear()
        self._wake.set()

    async def heartbeat(self) -> None:
        self._check()
        await self._conn.call(24, op.ack)

    async def get_owned_channels(self) -> frozenset[int]:
        self._check()
        assigned = await self._conn.call(13, wire.owned)
        self._restrict(assigned)
        return assigned

    async def get_last_committed(self) -> dict[int, TopicPosition]:
        self._check()
        return await self._conn.call(20, wire.last_committed)

    async def is_position_committed(self, channel: int, position: TopicPosition) -> bool:
        self._check()
        _check_channel(channel)
        return await self._conn.call(19, op.flag, wire.position_fields(channel, position))

    async def get_heads(self, channels: Collection[int] | None = None) -> dict[int, TopicPosition]:
        return await Navigation(self).heads(channels)

    async def seek(self, channel: int, position: TopicPosition) -> SeekResult:
        return await Navigation(self).seek(channel, position)

    def _decode(self, rows: list[wire.Delivery]) -> tuple[TopicElement[V], ...]:
        if len(rows) + len(self._receipts) > wire.LIMIT:
            raise BufferError("Too many uncommitted topic deliveries")
        batch = []
        for row in rows:
            value: V = self._conn._codec.deserialize(row.value)
            if value is None:
                raise ValueError("Unexpected null topic value")
            token = object()
            key = row.channel, row.position
            self._receipts[key] = token
            batch.append(TopicElement(value, row.channel, row.position, row.timestamp, (token, *key)))
        return tuple(batch)

    async def _receive(self, max_messages: int, complete_on_empty: bool) -> tuple[TopicElement[V], ...]:
        if type(max_messages) is not int or not 1 <= max_messages <= wire.LIMIT:
            raise ValueError("Expected a positive bounded message count")
        self._check()
        deadline = _deadline(self._conn._timeout)
        async with asyncio.timeout_at(deadline):
            await self._operations.acquire()
        try:
            return await self._poll(max_messages, complete_on_empty, deadline)
        finally:
            self._operations.release()

    async def _poll(self, limit: int, empty: bool, deadline: float) -> tuple[TopicElement[V], ...]:
        delay = 0.025
        while True:
            self._check()
            self._wake.clear()
            rows = await self._conn.call(
                26, lambda r: wire.received(r, limit), ((11, pof.Int32(limit)),), deadline=deadline
            )
            if rows:
                try:
                    return self._decode(rows)
                except BaseException:
                    self._conn.stop()
                    raise
            if empty:
                return ()
            # Wait only after a confirmed empty response. Keep the idle
            # notification reader armed between requests.
            async with asyncio.timeout_at(deadline):
                try:
                    await asyncio.wait_for(self._wake.wait(), delay)
                except TimeoutError:
                    delay = min(delay * 2, 0.5)

    def _validate(self, element: TopicElement[V]) -> None:
        channel, position = element.channel, element.position
        token = self._receipts.get((channel, position))
        if token is None or element._receipt != (token, channel, position):
            raise ValueError("Expected a current delivery from this subscriber")

    async def commit(self, element: TopicElement[V]) -> CommitResult:
        self._check()
        if not isinstance(element, TopicElement):
            raise ValueError("Expected a topic element")
        channel, pos = element.channel, element.position
        _check_channel(channel)
        fields = wire.position_fields(channel, pos)
        self._validate(element)
        async with Navigation(self).admit():
            self._check()
            assigned = await self._conn.exchange(13, wire.owned)
            self._restrict(assigned)
            # Drain any ownership notices following the assignment response.
            # No await between the final ownership check and writer.write.
            self._conn._arm(between_requests=True)
            reply = await self._conn.exchange(
                17,
                lambda r: wire.committed(r, channel, pos),
                fields,
                mutation=True,
                guard=lambda: self._validate(element),
            )
            if reply.successful:
                if self._receipts.get((channel, pos)) is not element._receipt[0]:
                    return CommitResult(
                        CommitStatus.UNOWNED, channel, pos, reply.head, "Ownership changed during commit"
                    )
                for key in tuple(self._receipts):
                    ch, at = key
                    if ch == channel and (at.page, at.offset) <= (pos.page, pos.offset):
                        del self._receipts[key]
            return reply
