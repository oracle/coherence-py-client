# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Dedicated Extend topic channels. No cache protocol, migration or automatic replay."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Callable, TypeVar, cast

from . import _extend_notice as notice
from . import _extend_topic_wire as topic
from . import _extend_wire as wire
from ._extend import Session, UncertainWrite, _deadline
from ._extend_wire import ProtocolError, Response
from ._pof import Compact, Int32, Int64
from .client import OperationNotSupportedError

if TYPE_CHECKING:
    from ._extend_client import ExtendSession

T = TypeVar("T")


class Channel(Session):
    """One topic, publisher or subscriber. Notifications and replies share one reader."""

    _topic_profile = True
    closed = False
    destroying = False
    _closing_reader: asyncio.Task[Response] | None = None
    info: topic.Opened
    on_assignment: Callable[[int, frozenset[int]], None] | None = None
    on_destroyed: Callable[[], None] | None = None

    async def open_handle(self, name: str, kind: int, group: str | None, deadline: float) -> None:
        self.name = name
        self.kind = kind
        fields: topic.Fields = ()
        if kind == topic.SUBSCRIBER:
            # Only poll again after the previous receive confirmed an empty batch.
            fields = ((12, Compact(True)),)
            if group is not None:
                fields += ((13, group),)
        async with self._admit(deadline):
            self.info = await self.exchange(
                kind, lambda r: topic.opened(r, kind, group), fields, service=True, mutation=True
            )
            channel = self.info.channel
            if channel == self._service:
                raise ProtocolError("Topic channel reused service ID")
            accepted = await self._request(
                0,
                wire.MESSAGING,
                wire.ACCEPT_CHANNEL,
                Response.channel,
                Int32(channel),
                extra=self._token(2),
                reply=14,
            )
            if accepted != channel:
                raise ProtocolError("Wrong topic channel accepted")

    async def _next_response(self) -> Response:
        while True:
            frame = await wire.read_frame(self._reader)
            r = Response(frame)
            channel, kind = r.packed(), r.packed()
            if kind == 0 or (channel == 0 and kind in (12, 14)):
                if not self._expect_reply:
                    raise ProtocolError("Unsolicited topic reply")
                return Response(frame)
            if not self._watching:
                raise ProtocolError("Topic notification before acceptance")
            if self._notice(channel, kind, r) and not self.destroying:
                raise ConnectionError("Topic channel closed by peer")
            # A terminal notice can precede the service destroy response.
            # Wait for the matching reply even when the topic is already gone.

    def _notice(self, channel: int, kind: int, r: Response) -> bool:
        if channel == 0 and kind == wire.CHANNEL_CLOSED:
            if notice.closed_channel(r) != self.info.channel:
                raise ProtocolError("Foreign topic channel closed")
            return True
        if channel != self.info.channel:
            raise ProtocolError("Unexpected topic event channel")
        r.expect(1)
        if self.kind == topic.TOPIC and kind == 4:
            topic.destroyed(r, self.name)
            self._end(r)
            if self.on_destroyed is not None:
                self.on_destroyed()
            return True
        if self.kind == topic.PUBLISHER and kind == 6:
            terminal = topic.publisher_event(r)
            self._end(r)
            return terminal
        if self.kind == topic.SUBSCRIBER and kind == 25:
            ordinal, assigned = topic.subscriber_event(r)
            self._end(r)
            if self.on_assignment is not None:
                self.on_assignment(ordinal, assigned)
            return ordinal in (0, 5, 6, 7)
        raise ProtocolError("Unexpected topic event kind")

    @staticmethod
    def _end(r: Response) -> None:
        if r.pos != len(r.data):
            raise ProtocolError("Trailing topic notification data")

    async def exchange(
        self,
        op: int,
        decode: Callable[[Response], T],
        fields: topic.Fields = (),
        *,
        service: bool = False,
        mutation: bool = False,
        guard: Callable[[], None] | None = None,
        query_result: wire.QueryResult | None = None,
    ) -> T:
        # Caller holds _admit. A commit's ownership check and write share one deadline.
        channel = self._service if service else self.info.channel
        if service:
            fields = ((1, self.name),) + fields
        packet = wire.frame(channel, op, 1, Int64(self._sequence + 1), extra=fields)
        async with self._dispatch(packet, mutation=mutation, guard=guard):
            self._sequence += 1
            response = await self._response()
            if self.closed:
                raise ConnectionError("Topic retired during request")
            return response.decode(channel, 1, 0, self._sequence, decode, query_result=query_result)

    async def call(
        self,
        op: int,
        decode: Callable[[Response], T],
        fields: topic.Fields = (),
        *,
        service: bool = False,
        mutation: bool = False,
        deadline: float | None = None,
    ) -> T:
        async with self._admit(deadline):
            return await self.exchange(op, decode, fields, service=service, mutation=mutation)

    def _retire(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.on_destroyed = None
        self.on_assignment = None
        super()._retire()
        self.on_retire = None

    def stop(self) -> None:
        # Wake an in-flight operation as a connection loss. Do not inject
        # cancellation into the application task awaiting the idle reader.
        if not self.closed and self._expect_reply:
            self._reader.set_exception(ConnectionError("Topic handle released"))
            self._closing_reader, self._idle = self._idle, None
        self._retire()

    async def finish(self) -> None:
        self.stop()
        if self._closing_reader is not None:
            await asyncio.gather(self._closing_reader, return_exceptions=True)
        await self.close()


class Profile:
    """Bound acquisitions to the session lifetime, including dial and acceptance."""

    def __init__(self, owner: ExtendSession):
        self.owner = owner
        self.pending: dict[asyncio.Task[Channel], Channel | None] = {}

    def deadline(self) -> float:
        return _deadline(self.owner.options.request_timeout_seconds)

    async def _open(self, name: str, kind: int, group: str | None, deadline: float) -> Channel:
        try:
            conn = await self.owner._route.connect(self.owner._codec, deadline, factory=Channel)
        except wire.Rejected as error:
            raise OperationNotSupportedError("Extend Topics negotiation rejected") from error
        channel = cast(Channel, conn)
        channel._timeout = self.owner.options.request_timeout_seconds
        try:
            await channel.open_handle(name, kind, group, deadline)
            return channel
        except BaseException:
            await channel.finish()
            raise

    async def open(
        self, name: str, kind: int, group: str | None, deadline: float, parent: Channel | None = None
    ) -> Channel:
        self.owner._require_open()
        task = asyncio.create_task(self._open(name, kind, group, deadline))
        self.pending[task] = parent
        try:
            channel = await task
        except asyncio.CancelledError as error:
            if task.done() and not task.cancelled() and task.exception() is None:
                await task.result().finish()
            self._check_owner(parent, error)
            raise
        finally:
            del self.pending[task]
        if self.owner.closed:
            await channel.finish()
            raise ConnectionError("Session closed during topic acquisition")
        return channel

    def _check_owner(self, parent: Channel | None, error: asyncio.CancelledError) -> None:
        # Closing a parent cancels our private dial task. A caller cancellation
        # still takes precedence and keeps any uncertainty as its cause.
        self.owner._require_open(error)
        caller = asyncio.current_task()
        if parent is not None and parent.closed and caller is not None and not caller.cancelling():
            if isinstance(error.__cause__, UncertainWrite):
                raise error.__cause__ from None
            raise ConnectionError("Topic released during acquisition") from error

    def cancel_children(self, parent: Channel) -> None:
        for task, channel in self.pending.items():
            if channel is parent:
                task.cancel()

    async def close(self) -> None:
        pending = tuple(self.pending)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
