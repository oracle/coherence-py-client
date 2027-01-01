# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native asyncio cache connection. Serial admission with no automatic recovery."""

from __future__ import annotations

import asyncio
import math
from contextlib import asynccontextmanager
from typing import AsyncIterator, Callable, TypeVar

from . import _extend_wire as wire
from ._extend_wire import ProtocolError, Response
from .pof import Binary, Int32, Int64, PofContext, PofFrame
from .serialization import PofSerializer
from .write_bundle import WriteOutcomeUnknown

T = TypeVar("T")
_TIMEOUT = 10.0


def _deadline(timeout: float) -> float:
    from . import _TIMEOUT_CONTEXT_VAR

    seconds = _TIMEOUT_CONTEXT_VAR.get(timeout)
    if not math.isfinite(seconds) or seconds <= 0:
        raise TimeoutError("Expected a finite positive Extend request timeout")
    return asyncio.get_running_loop().time() + min(seconds, _TIMEOUT)


class UncertainWrite(WriteOutcomeUnknown):
    """The peer may have applied the change. Never replay it automatically."""


class Session:
    """One loopback connection, one outstanding exchange across all channels."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, codec: PofSerializer):
        self._reader = reader
        self._writer = writer
        self._gate = asyncio.Lock()
        self._deadline = 0.0
        self._timeout = _TIMEOUT
        self.on_retire: Callable[[], None] | None = None
        self._sequence = 0
        self._service = 0
        self._caches: dict[str, Cache] = {}
        self._codec = codec

    @classmethod
    async def connect(
        cls, port: int, context: PofContext | None = None, *, request_timeout: float = _TIMEOUT
    ) -> Session:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid loopback port")
        deadline = _deadline(request_timeout)
        codec = PofSerializer(context)
        async with asyncio.timeout_at(deadline):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            session = cls(reader, writer, codec)
            session._timeout = request_timeout
            session._deadline = deadline
            try:
                await session._request(
                    0, wire.MESSAGING, wire.OPEN_CONNECTION, Response.connection, *wire.connection_fields()
                )
                session._service = await session._request(
                    0,
                    wire.MESSAGING,
                    wire.OPEN_CHANNEL,
                    Response.channel,
                    "CacheServiceProtocol",
                    "CacheServiceProxy",
                    reply=12,
                )
            except BaseException:
                await session.close()
                raise
            return session

    async def close(self) -> None:
        self._caches.clear()
        self._writer.close()
        try:
            async with asyncio.timeout(_TIMEOUT):
                await self._writer.wait_closed()
        except OSError:
            self._writer.transport.abort()

    @asynccontextmanager
    async def _admit(self, deadline: float | None = None) -> AsyncIterator[None]:
        if deadline is None:
            deadline = _deadline(self._timeout)
        async with asyncio.timeout_at(deadline):
            await self._gate.acquire()
        try:
            # Only the holder may dispatch. Ensure and accept share the budget.
            self._deadline = deadline
            self._check_open()
            yield
        finally:
            self._gate.release()

    def _check_open(self) -> None:
        if self._writer.is_closing() or self._reader.at_eof():
            self._retire()
            raise ConnectionError("Extend session closed")

    def _retire(self) -> None:
        self._caches.clear()
        self._writer.transport.abort()
        if self.on_retire is not None:
            self.on_retire()

    @asynccontextmanager
    async def _dispatch(self, packet: bytes, *, mutation: bool = False) -> AsyncIterator[None]:
        # Honor pending cancellation before handing any bytes to the stream.
        await asyncio.sleep(0)
        self._check_open()
        if asyncio.get_running_loop().time() >= self._deadline:
            raise TimeoutError("Extend deadline expired before dispatch")
        try:
            async with asyncio.timeout_at(self._deadline):
                self._writer.write(packet)
                await self._writer.drain()
                yield
        except BaseException as error:
            # Neither an interrupted drain nor a lost response proves a write
            # failed. Retire all channels so a late response cannot be reused.
            self._retire()
            if mutation:
                unknown = UncertainWrite("Extend write outcome is unknown")
                if isinstance(error, asyncio.CancelledError):
                    raise error from unknown
                if isinstance(error, Exception):
                    raise unknown from error
            raise

    async def _request(
        self, channel: int, version: int, kind: int, result: Callable[[Response], T], *fields: object, reply: int = 0
    ) -> T:
        self._sequence += 1
        request = self._sequence
        packet = wire.frame(channel, kind, version, Int64(request), *fields)
        mutation = version == wire.CACHE and kind in (wire.PUT, wire.REMOVE)
        async with self._dispatch(packet, mutation=mutation):
            response = Response(await wire.read_frame(self._reader))
            if self._writer.is_closing():
                raise ConnectionError("Extend session closed during request")
            return response.decode(channel, version, reply, request, result)

    async def ensure(self, name: str) -> Cache:
        if type(name) is not str or not name:
            raise ValueError("Expected a cache name")
        async with self._admit():
            if name in self._caches:
                return self._caches[name]
            channel = await self._request(self._service, wire.SERVICE, wire.ENSURE_CACHE, Response.cache_uri, name)
            try:
                if channel == self._service or any(c._channel == channel for c in self._caches.values()):
                    raise ProtocolError("Cache channel already in use")
                accepted = await self._request(
                    0, wire.MESSAGING, wire.ACCEPT_CHANNEL, Response.channel, Int32(channel), reply=14
                )
                if accepted != channel:
                    raise ProtocolError("Wrong cache channel accepted")
            except BaseException:
                # The peer has allocated a channel, but we cannot use it.
                self._retire()
                raise
            cache = Cache(self, name, channel)
            self._caches[name] = cache
            return cache


class Cache:
    def __init__(self, session: Session, name: str, channel: int):
        self._session = session
        self._name = name
        self._channel = channel

    def _check_active(self) -> None:
        if self._session._caches.get(self._name) is not self:
            if self._session._writer.is_closing():
                raise ConnectionError("Extend session closed")
            raise RuntimeError("Extend cache released")

    async def _call(self, kind: int, key: object, value: object = None) -> PofFrame | None:
        session = self._session
        self._check_active()
        deadline = _deadline(session._timeout)
        # Freeze both operands before waiting behind any other cache channel.
        encoded = Binary(session._codec.serialize_key(key))
        payload = (Binary(session._codec.serialize(value)),) if kind == wire.PUT else ()
        async with session._admit(deadline):
            self._check_active()
            if kind == wire.GET_ALL:
                return await session._request(
                    self._channel, wire.CACHE, kind, lambda r: r.singleton(encoded.value), [encoded]
                )
            return await session._request(self._channel, wire.CACHE, kind, Response.previous, encoded, *payload)

    async def lookup(self, key: object) -> PofFrame | None:
        """No row returns None. A present null retains its complete POF frame."""
        return await self._call(wire.GET_ALL, key)

    async def put(self, key: object, value: object) -> PofFrame | None:
        return await self._call(wire.PUT, key, value)

    async def remove(self, key: object) -> PofFrame | None:
        return await self._call(wire.REMOVE, key)

    async def release(self) -> None:
        session = self._session
        async with session._admit():
            if session._caches.get(self._name) is self:
                packet = wire.frame(0, wire.CHANNEL_CLOSED, wire.MESSAGING, Int32(self._channel))
                async with session._dispatch(packet):
                    # One-way notification. Release never destroys stored data.
                    session._caches.pop(self._name, None)
