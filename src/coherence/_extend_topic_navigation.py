# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Simple subscriber navigation, bound to one assignment and connection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from . import _extend_topic_wire as wire
from . import _pof as pof
from ._extend import UncertainWrite, _deadline
from ._extend_wire import ProtocolError, QueryResult, Response
from .client import OperationNotSupportedError
from .topic import SeekResult, TopicPosition, _channels, _check_channel

if TYPE_CHECKING:
    from ._extend_topics import _Subscriber

T = TypeVar("T")


def _pair(p: TopicPosition) -> tuple[int, int]:
    return p.page, p.offset


def _boundary(p: TopicPosition) -> bool:
    return p.page >= 0 and p.offset >= -1


def _unset(p: TopicPosition) -> bool:
    return p.page == -1 and p.offset in (-1, 0x7FFFFFFF)


def _seek_result(r: Response, channel: int) -> SeekResult:
    r.expect(pof._MAP, 1)
    if wire.count(r) != channel:
        raise ProtocolError("Unexpected seek channel")
    r.expect(589, 1, 0)
    head = wire._position(r)
    r.expect(1)
    actual = wire._position(r)
    r.expect(-1)
    before_zero = actual == TopicPosition(-1, 0x7FFFFFFF) and head == TopicPosition(0, 0)
    if min(head.page, head.offset) < 0 or not (_boundary(actual) or before_zero) or _pair(actual) >= _pair(head):
        raise ProtocolError("Invalid seek boundaries")
    return SeekResult(channel, actual, head)


class Navigation:
    def __init__(self, subscriber: _Subscriber[Any]):
        self.sub = subscriber
        self.conn = subscriber._conn
        self.epoch = subscriber._allocation

    @asynccontextmanager
    async def admit(self) -> AsyncIterator[None]:
        self.sub._check()
        deadline = _deadline(self.conn._timeout)
        async with asyncio.timeout_at(deadline):
            await self.sub._operations.acquire()
        try:
            async with self.conn._admit(deadline):
                self.sub._check()
                yield
        finally:
            self.sub._operations.release()

    def check(self) -> None:
        self.sub._check()
        if self.sub._allocation != self.epoch:
            raise ValueError("Subscriber assignment changed during navigation")

    async def exchange(
        self, op: int, decode: Callable[[Response], T], fields: wire.Fields = (), *, mutation: bool = False
    ) -> T:
        def checked(r: Response) -> T:
            result = decode(r)
            self.check()
            return result

        result = await self.conn.exchange(
            op,
            checked,
            fields,
            mutation=mutation,
            guard=self.check,
            query_result=QueryResult.ENTRIES if op == 23 else None,
        )
        # Consume notifications queued behind the reply before using this
        # assignment for a follow-up request or returning an observation.
        try:
            self.conn._arm(between_requests=True)
            await asyncio.sleep(0)
            self.check()
        except (Exception, asyncio.CancelledError) as error:
            if mutation:
                self.uncertain(error)
            raise
        return result

    def uncertain(self, error: BaseException) -> None:
        self.conn.stop()
        unknown = UncertainWrite("Seek acknowledged but progress or ownership is unverified")
        if isinstance(error, asyncio.CancelledError):
            raise error from unknown
        raise unknown from error

    async def allocation(self, requested: tuple[int, ...] | None) -> frozenset[int]:
        if self.sub.group is None:
            count = await self.conn.exchange(1, wire.channel_count, service=True)
            if count > wire.LIMIT:
                raise ProtocolError("Too many topic channels")
            owned = frozenset(range(count))
        else:
            owned = await self.conn.exchange(13, wire.owned)
            self.sub._restrict(owned)
        self.epoch = self.sub._allocation
        self.conn._arm(between_requests=True)
        await asyncio.sleep(0)
        self.check()
        if requested is not None and not set(requested) <= owned:
            raise ValueError("Requested channel is not owned by this subscriber")
        return owned

    async def heads(self, channels: Collection[int] | None) -> dict[int, TopicPosition]:
        selected = None if channels is None else _channels(channels)
        self.sub._check()
        if selected == ():
            return {}
        if selected is not None and len(selected) > wire.LIMIT:
            raise ValueError("Too many topic channels")
        async with self.admit():
            owned = await self.allocation(selected)

            def tails(r: Response) -> dict[int, TopicPosition]:
                result = wire.last_committed(r)
                if any(not (_boundary(p) or _unset(p)) for p in result.values()):
                    raise ProtocolError("Invalid subscriber tail")
                return result

            retained = await self.exchange(22, tails)
            selected = tuple(sorted(owned)) if selected is None else selected
            active = tuple(ch for ch in selected if ch in retained and min(_pair(retained[ch])) >= 0)
            if not active:
                return {}

            def decode(r: Response) -> dict[int, TopicPosition]:
                result = wire.last_committed(r)
                if result.keys() != set(active) or any(p.page < 0 or p.offset != -1 for p in result.values()):
                    raise ProtocolError("Invalid selected subscriber heads")
                return result

            return await self.exchange(21, decode, ((10, pof.Int32Array(active)),))

    async def seek(self, channel: int, position: TopicPosition) -> SeekResult:
        self.sub._check()
        if not self.sub._verified_seek:
            raise OperationNotSupportedError("Extend seek requires verified_topic_seek on a qualified deployment")
        _check_channel(channel)
        if (
            not isinstance(position, TopicPosition)
            or type(position.page) is not int
            or not 0 <= position.page < 1 << 63
            or type(position.offset) is not int
            or not -1 <= position.offset < 1 << 31
        ):
            raise ValueError("Expected a paged seek boundary")
        value = pof.UserType(580, 0, ((0, pof.Int64(position.page)), (1, pof.Int32(position.offset))))
        fields = ((11, {pof.Int32(channel): value}),)
        async with self.admit():
            await self.allocation((channel,))
            # Once the mutation is acknowledged, later failures cannot establish
            # that either delivery state or durable progress was left unchanged.
            result = await self.exchange(23, lambda r: _seek_result(r, channel), fields, mutation=True)
            for key in tuple(self.sub._receipts):
                if key[0] == channel:
                    del self.sub._receipts[key]
            try:
                if self.sub.group is not None:
                    progress = await self.exchange(20, wire.last_committed)
                    last = progress.get(channel)
                    if (
                        last is not None
                        and not _unset(last)
                        and (not _boundary(last) or _pair(last) > _pair(result.seeked_to))
                    ):
                        raise ProtocolError("Group commit remains ahead of seek position")
                self.check()
            except (Exception, asyncio.CancelledError) as error:
                self.uncertain(error)
            return result
