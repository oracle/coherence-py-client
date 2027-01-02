# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native asyncio cache connection. Serial admission with no automatic recovery."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from contextlib import asynccontextmanager
from contextvars import Context
from typing import AsyncIterator, Awaitable, Callable, TypeVar

from . import _extend_notice as notice
from . import _extend_operations as op
from . import _extend_wire as wire
from ._extend_wire import ProtocolError, Response
from ._pof import Compact
from .pof import Binary, Int32, Int64, PofContext, PofFrame
from .serialization import PofSerializer
from .transport import ExtendOptions, _Endpoint
from .write_bundle import WriteOutcomeUnknown

T = TypeVar("T")
_TIMEOUT = 10.0


def _deadline(timeout: float) -> float:
    from . import _TIMEOUT_CONTEXT_VAR

    seconds = _TIMEOUT_CONTEXT_VAR.get(timeout)
    if not math.isfinite(seconds) or seconds <= 0:
        raise TimeoutError("Expected a finite positive Extend request timeout")
    return asyncio.get_running_loop().time() + min(seconds, _TIMEOUT)


def _destroyed(response: Response) -> None:
    if not op.flag(response):
        raise ProtocolError("Cache destruction was not acknowledged")


class UncertainWrite(WriteOutcomeUnknown):
    """The peer may have applied the change. Never replay it automatically."""


class Session:
    """One physical connection with one outstanding exchange across all channels."""

    _topic_profile = False

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, codec: PofSerializer):
        self._reader = reader
        self._writer = writer
        self._gate = asyncio.Lock()
        self._deadline = 0.0
        self._timeout = _TIMEOUT
        self._identity: bytes | None = None
        self.endpoint = ""
        self.on_retire: Callable[[], None] | None = None
        self._watching = False
        self._expect_reply = False
        self._idle: asyncio.Task[Response] | None = None
        self.on_notification: Callable[[Cache, notice.EntryEvent | None, bool], Awaitable[None]] | None = None
        self._sequence = 0
        self._service = 0
        self.service_version = wire.SERVICE
        self.cache_version = 0
        self._caches: dict[str, Cache] = {}
        self._retired_channels: deque[int] = deque(maxlen=1024)
        self._codec = codec

    @classmethod
    async def connect(
        cls, port: int, context: PofContext | None = None, *, request_timeout: float = _TIMEOUT
    ) -> Session:
        # Standalone single-connection entry point for the interoperability proof.
        from ._extend_route import Route

        return await Route(ExtendOptions(port=port, plaintext=True), "").connect(
            PofSerializer(context), _deadline(request_timeout)
        )

    async def negotiate(
        self,
        deadline: float,
        *,
        cluster: str | None,
        service: str | None,
        directory: bool,
        redirected: bool,
        identity: bytes | None,
    ) -> None:
        self._deadline = deadline
        protocol, receiver = (
            ("NameServiceProtocol", "NameService") if directory else ("CacheServiceProtocol", "CacheServiceProxy")
        )
        if self._topic_profile:
            protocol, receiver = "TopicServiceProtocol", "TopicServiceProxy"
        self._identity = identity
        fields: list[tuple[int, object]] = []
        if identity is not None:
            fields.append((4, identity))
        if cluster is not None:
            fields.append((6, cluster))
        if service is not None:
            fields.append((7, service))
        if not directory:
            fields.append((10, Compact(True)))
            if redirected:
                fields.append((11, Compact(True)))

        def opened(response: Response) -> None:
            response.connection()
            if not directory and not self._topic_profile:
                self.service_version, self.cache_version = response.versions()

        await self._request(
            0,
            wire.MESSAGING,
            wire.OPEN_CONNECTION,
            opened,
            *wire.connection_fields(directory=directory, topics=self._topic_profile),
            extra=tuple(fields),
            proxy_open=not directory,
            redirected=redirected,
        )
        self._service = await self._request(
            0,
            wire.MESSAGING,
            wire.OPEN_CHANNEL,
            Response.channel,
            protocol,
            receiver,
            extra=self._token(3),
            reply=12,
        )

    def _token(self, index: int) -> tuple[tuple[int, object], ...]:
        return () if self._identity is None else ((index, self._identity),)

    async def discover(self, name: str) -> _Endpoint:
        endpoint = await self._request(self._service, wire.SERVICE, 1, Response.lookup, name)
        if endpoint is None:
            raise LookupError("Extend proxy service not found")
        return endpoint

    def watch(self) -> None:
        """Keep the single response reader active between operations for notifications."""
        self._watching = True
        self._arm()

    def _arm(self, *, between_requests: bool = False) -> None:
        if self._gate.locked() and not between_requests:
            return
        if self._watching and self._idle is None and not self._writer.is_closing():
            self._idle = asyncio.create_task(self._next_response(), context=Context())
            self._idle.add_done_callback(self._idle_done)

    def _idle_done(self, task: asyncio.Task[Response]) -> None:
        if not task.cancelled() and task.exception() is not None and self._idle is task:
            self._retire()

    async def _response(self) -> Response:
        if self._idle is None:
            return await self._next_response()
        try:
            return await self._idle
        finally:
            self._idle = None

    async def _next_response(self) -> Response:
        while True:
            frame = await wire.read_frame(self._reader)
            reader = Response(frame)
            channel, kind = reader.packed(), reader.packed()
            close = channel == 0 and kind == wire.CHANNEL_CLOSED
            if close:
                channel = notice.closed_channel(reader)
            elif not channel or kind not in (notice.EVENT, notice.NO_STORAGE):
                if not self._expect_reply:
                    raise ProtocolError("Unsolicited Extend response")
                return Response(frame)
            await self._notify(channel, reader, kind)
            self._check_open()

    async def _notify(self, channel: int, reader: Response, kind: int) -> None:
        cache = next((c for c in self._caches.values() if c._channel == channel), None)
        if cache is None:
            if channel in self._retired_channels:
                return
            raise ProtocolError("Unknown notification channel")
        if kind == notice.NO_STORAGE:
            # This profile has no positive storage restoration notification.
            reader.expect(self.cache_version)
            if self.cache_version >= 12:
                reader.optional_trace(0)
            reader.expect(-1)
            raise ConnectionError("Extend storage unavailable")
        close = kind == wire.CHANNEL_CLOSED
        message = None if close else notice.event(reader, self.cache_version)
        if self.on_notification is not None:
            await self.on_notification(cache, message, close)
        if close:
            self._detach(cache)

    def _detach(self, cache: Cache) -> None:
        # A service ACK can precede the cache channel's close notification.
        # Remember only recent IDs on this connection, never cache objects.
        if self._caches.get(cache._name) is cache:
            del self._caches[cache._name]
            self._retired_channels.append(cache._channel)

    async def destroy(self, cache: Cache, deadline: float) -> None:
        async with self._admit(deadline):
            cache._check_active()
            # A peer can close this channel during the pre-dispatch yield.
            # Never apply a name-based destroy after observing that loss.
            await self._request(
                self._service, self.service_version, 2, _destroyed, cache._name, guard=cache._check_active
            )
            self._detach(cache)

    async def close(self) -> None:
        self._caches.clear()
        self._watching = False
        self.on_notification = None
        idle, self._idle = self._idle, None
        if idle is not None:
            idle.cancel()
            await asyncio.gather(idle, return_exceptions=True)
        self._writer.close()
        try:
            async with asyncio.timeout(_TIMEOUT):
                await self._writer.wait_closed()
        except OSError:
            self._writer.transport.abort()
        except asyncio.CancelledError:
            self._writer.transport.abort()
            raise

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
            self._arm()

    def _check_open(self) -> None:
        if self._writer.is_closing() or self._reader.at_eof() or self._reader.exception() is not None:
            self._retire()
            raise ConnectionError("Extend session closed")

    def _retire(self) -> None:
        self._watching = False
        self.on_notification = None
        idle = self._idle
        if idle is not None and not idle.done() and idle is not asyncio.current_task():
            idle.cancel()
        self._caches.clear()
        self._writer.transport.abort()
        if self.on_retire is not None:
            self.on_retire()

    @asynccontextmanager
    async def _dispatch(
        self, packet: bytes, *, mutation: bool = False, reply: bool = True, guard: Callable[[], None] | None = None
    ) -> AsyncIterator[None]:
        await self._before_dispatch()
        async with self._transmit(packet, mutation, reply, guard):
            yield

    async def _before_dispatch(self) -> None:
        # Honor pending cancellation before handing any bytes to the stream.
        await asyncio.sleep(0)
        self._check_open()

    @asynccontextmanager
    async def _transmit(
        self, packet: bytes, mutation: bool, reply: bool, guard: Callable[[], None] | None
    ) -> AsyncIterator[None]:
        if asyncio.get_running_loop().time() >= self._deadline:
            raise TimeoutError("Extend deadline expired before dispatch")
        if guard is not None:
            guard()
        try:
            async with asyncio.timeout_at(self._deadline):
                self._expect_reply = reply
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
        finally:
            self._expect_reply = False

    async def _request(
        self,
        channel: int,
        version: int,
        kind: int,
        result: Callable[[Response], T],
        *fields: object,
        reply: int = 0,
        extra: tuple[tuple[int, object], ...] = (),
        proxy_open: bool = False,
        redirected: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> T:
        self._sequence += 1
        request = self._sequence
        packet = wire.frame(channel, kind, version, Int64(request), *fields, extra=extra)
        mutation = (version == self.cache_version and kind in (wire.PUT, wire.REMOVE)) or (
            version == self.service_version and kind == 2
        )
        async with self._dispatch(packet, mutation=mutation, guard=guard):
            response = await self._response()
            if self._writer.is_closing():
                raise ConnectionError("Extend session closed during request")
            return response.decode(
                channel, version, reply, request, result, proxy_open=proxy_open, redirected=redirected
            )

    async def release_name(self, name: str, deadline: float) -> None:
        cache = self._caches.get(name)
        if cache is not None:
            await cache.release(deadline)

    async def ensure(self, name: str, deadline: float | None = None) -> Cache:
        if type(name) is not str or not name:
            raise ValueError("Expected a cache name")
        async with self._admit(deadline):
            if name in self._caches:
                return self._caches[name]
            channel = await self._request(
                self._service, self.service_version, wire.ENSURE_CACHE, Response.cache_uri, name
            )
            try:
                if channel == self._service or any(c._channel == channel for c in self._caches.values()):
                    raise ProtocolError("Cache channel already in use")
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
                    raise ProtocolError("Wrong cache channel accepted")
            except BaseException:
                # The peer has allocated a channel, but we cannot use it.
                self._retire()
                raise
            if channel in self._retired_channels:
                self._retired_channels.remove(channel)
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
        return await self.call(kind, encoded, payload, deadline)

    async def call(self, kind: int, encoded: Binary, payload: tuple[Binary, ...], deadline: float) -> PofFrame | None:
        session = self._session
        async with session._admit(deadline):
            self._check_active()
            if kind == wire.GET_ALL:
                return await session._request(
                    self._channel, session.cache_version, kind, lambda r: r.singleton(encoded.value), [encoded]
                )
            return await session._request(
                self._channel, session.cache_version, kind, Response.previous, encoded, *payload
            )

    async def execute(
        self,
        request: op.Request[T] | Callable[[], op.Request[T]],
        deadline: float,
        *,
        guard: Callable[[], None] | None = None,
    ) -> T:
        session = self._session
        async with session._admit(deadline):
            await session._before_dispatch()
            self._check_active()
            # A bundle can lose individual callers while waiting for admission.
            # Resolve its final membership without yielding before write().
            if callable(request):
                request = request()
            session._sequence += 1
            sequence = session._sequence
            packet = request.packet(self._channel, session.cache_version, sequence)
            async with session._transmit(packet, request.mutation, True, guard):
                response = await session._response()
                if session._writer.is_closing():
                    raise ConnectionError("Extend session closed during request")
                return response.decode(
                    self._channel,
                    session.cache_version,
                    request.reply,
                    sequence,
                    request.decode,
                    query_result=request.query_result,
                )

    async def lookup(self, key: object) -> PofFrame | None:
        """No row returns None. A present null retains its complete POF frame."""
        return await self._call(wire.GET_ALL, key)

    async def put(self, key: object, value: object) -> PofFrame | None:
        return await self._call(wire.PUT, key, value)

    async def remove(self, key: object) -> PofFrame | None:
        return await self._call(wire.REMOVE, key)

    async def release(self, deadline: float | None = None) -> None:
        session = self._session
        async with session._admit(deadline):
            if session._caches.get(self._name) is self:
                packet = wire.frame(0, wire.CHANNEL_CLOSED, wire.MESSAGING, Int32(self._channel))
                async with session._dispatch(packet, reply=False):
                    # One-way notification. Release never destroys stored data.
                    session._detach(self)
