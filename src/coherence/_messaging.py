# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent v1 messaging streams on the session's existing channel."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any, Callable, Generic, Literal, TypeVar

import grpc
from google.protobuf.any_pb2 import Any as Envelope
from google.protobuf.message import Message

from . import queue_service_messages_v1_pb2 as queue
from . import topic_service_messages_v1_pb2 as topic
from .proxy_service_messages_v1_pb2 import ProxyRequest, ProxyResponse
from .proxy_service_v1_pb2_grpc import ProxyServiceStub
from .util import RequestFactoryV1

if TYPE_CHECKING:
    from .client import Session

Protocol = Literal["QueueService", "TopicService"]
_MAX_PENDING = 256
_MAX_BYTES = 16 * 1024 * 1024


E = TypeVar("E", bound=Enum)


class LifecycleListeners(Generic[E]):
    """Local name callbacks scheduled outside the shared response reader."""

    def __init__(self, events: type[E], name: str):
        self._events = events
        self._name = name
        self._callbacks: dict[E, list[Callable[[str], None]]] = {}

    def on(self, event: E, callback: Callable[[str], None]) -> None:
        if not isinstance(event, self._events) or not callable(callback) or iscoroutinefunction(callback):
            raise TypeError("Expected a lifecycle event and a synchronous callback")
        callbacks = self._callbacks.setdefault(event, [])
        if callback not in callbacks:
            callbacks.append(callback)

    def off(self, event: E, callback: Callable[[str], None]) -> None:
        callbacks = self._callbacks.get(event)
        if callbacks and callback in callbacks:
            callbacks.remove(callback)

    def emit(self, event: E, *, final: bool = False) -> None:
        for callback in self._callbacks.get(event, ()):
            asyncio.get_running_loop().call_soon(callback, self._name)
        if final:
            self._callbacks.clear()


class RemoteError(RuntimeError):
    """The proxy returned an Error for a specific operation."""


def timeout(session: Session) -> float:
    from . import _TIMEOUT_CONTEXT_VAR

    return _TIMEOUT_CONTEXT_VAR.get(session.options.request_timeout_seconds)


def pack(value: Message) -> Envelope:
    envelope = Envelope()
    envelope.Pack(value)
    return envelope


def unpack(envelope: Envelope, target: Any) -> Any:
    if not envelope.Unpack(target):
        raise ValueError(f"Expected {target.DESCRIPTOR.full_name}, received {envelope.type_url}")
    return target


@dataclass
class _Call:
    future: asyncio.Future[Any]
    target: int
    empty: bool
    result: Any = None
    size: int = 0


class Messaging:
    """Session owner. A stream instance is also the generation of its proxy IDs."""

    def __init__(self, session: Session):
        self.session = session
        self._streams: dict[Protocol, Stream] = {}
        self._retained: set[Stream] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def open(self, protocol: Protocol, *, independent: bool = False) -> Stream:
        from .client import OperationNotSupportedError

        if self.session.closed:
            raise RuntimeError("Session is closed")
        if self.session._protocol_version != 1:
            raise OperationNotSupportedError(f"{protocol} requires gRPC v1")
        if self.session.format not in ("json", "pof"):
            raise OperationNotSupportedError(f"{protocol} requires a JSON or POF session")
        if independent:
            dedicated = self.child(protocol)
            await dedicated.ready()
            return dedicated
        stream = self._streams.get(protocol)
        if stream is None or stream.closed:
            stream = Stream(self, protocol)
            self._streams[protocol] = stream
        await stream.ready()
        return stream

    def child(self, protocol: Protocol) -> Stream:
        """Register a separately cancellable stream before its first await."""
        if self.session.closed:
            raise RuntimeError("Session is closed")
        stream = Stream(self, protocol)
        self._retained.add(stream)
        return stream

    def track(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def close(self) -> None:
        for stream in [*self._streams.values(), *self._retained]:
            stream.close()
        self._streams.clear()

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


class Stream:
    """Single writer and reader. No operations are retried across generations."""

    def __init__(self, owner: Messaging, protocol: Protocol):
        self.session = owner.session
        self.protocol = protocol
        self.server_version = ""
        self._owner = owner
        self._rpc = ProxyServiceStub(self.session.channel).subChannel(wait_for_ready=self.session._ready_enabled)
        self._init = RequestFactoryV1.init_sub_channel(self.session.scope, self.session.format, protocol)
        self._last_id = self._init.id
        self._ready = asyncio.Event()
        self._waiters = 0
        self._error: Exception | None = None
        self._draining = False
        self._pending: dict[int, _Call] = {}
        self._queued: dict[int, tuple[ProxyRequest, float]] = {}
        self._wake = asyncio.Event()
        self._bytes = 0
        self._writer: asyncio.Task[None] | None = None
        self.on_event: Callable[[Any], None] | None = None
        self.on_close: Callable[[], None] | None = None
        self._reader = asyncio.create_task(self._read())
        owner.track(self._reader)

    @property
    def closed(self) -> bool:
        return self._error is not None

    async def ready(self) -> None:
        if self._waiters >= _MAX_PENDING:
            raise BufferError("Too many pending service opens")
        self._waiters += 1
        try:
            limit = timeout(self.session)
            ready_limit = self.session.options.ready_timeout_seconds
            async with asyncio.timeout(min(limit, ready_limit) if ready_limit > 0 else limit):
                await self._ready.wait()
            if self._error is not None:
                raise self._error
        finally:
            self._waiters -= 1
            if not self._waiters and not self._ready.is_set():
                self.close()

    async def call(self, op: str, target: int = 0, body: Message | None = None) -> Any:
        if self.closed or self._draining or self.session.closed:
            raise ConnectionError(f"{self.protocol} stream is closed")
        if len(self._pending) >= _MAX_PENDING:
            raise BufferError("Too many pending messaging operations")
        end = asyncio.get_running_loop().time() + timeout(self.session)
        if self.protocol == "QueueService":
            request: Any = queue.NamedQueueRequest(type=queue.NamedQueueRequestType.Value(op))
            if target:
                request.queueId = target
        else:
            request = topic.TopicServiceRequest(type=topic.TopicServiceRequestType.Value(op))
            if target:
                request.proxyId = target
        if body is not None:
            request.message.CopyFrom(pack(body))
        self._last_id += 1
        key = self._last_id
        frame = ProxyRequest(id=key, message=pack(request))
        if self._bytes + frame.ByteSize() > _MAX_BYTES:
            raise BufferError("Messaging buffer limit exceeded")
        future = asyncio.get_running_loop().create_future()
        self._pending[key] = _Call(future, target, op in ("Destroy", "Clear"))
        self._queued[key] = (frame, end)
        self._bytes += frame.ByteSize()
        self._wake.set()
        try:
            async with asyncio.timeout_at(end):
                return await future
        finally:
            self._retire(key)
            if self._draining and not self._pending:
                self.close()

    def detach(self, *, drain: bool) -> None:
        """Use a fresh stream for new names. Existing handles keep their IDs."""
        if self.closed:
            return
        if self._owner._streams.get(self.protocol) is self:
            del self._owner._streams[self.protocol]
        self._owner._retained.add(self)
        if drain:
            self._draining = True
            if not self._pending:
                self.close()

    def _retire(self, key: int) -> None:
        if (call := self._pending.pop(key, None)) is not None:
            self._bytes -= call.size
        if (queued := self._queued.pop(key, None)) is not None:
            self._bytes -= queued[0].ByteSize()

    async def _write(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                while self._queued:
                    key = next(iter(self._queued))
                    frame, end = self._queued.pop(key)
                    try:
                        if self._pending[key].future.done() or asyncio.get_running_loop().time() >= end:
                            continue
                        # Caller cancellation cannot cancel a shared gRPC write.
                        async with asyncio.timeout_at(end):
                            await self._rpc.write(frame)
                    finally:
                        self._bytes -= frame.ByteSize()
                        del frame
        except Exception as exc:
            self.close(exc)
        finally:
            self.close()

    async def _read(self) -> None:
        try:
            await self._rpc.write(self._init)
            header = await self._rpc.read()
            if self.closed:
                return
            if header is grpc.aio.EOF or header.id != self._init.id:
                raise ConnectionError(f"Missing {self.protocol} initialization")
            if header.HasField("error"):
                raise RemoteError(header.error.message)
            if not header.HasField("init") or header.init.protocolVersion != 1:
                raise ConnectionError(f"Invalid {self.protocol} negotiation")
            self.server_version = header.init.version
            self._writer = asyncio.create_task(self._write())
            self._owner.track(self._writer)
            self._ready.set()
            while not self.closed:
                frame = await self._rpc.read()
                if frame is grpc.aio.EOF:
                    raise ConnectionError(f"{self.protocol} stream ended")
                if not self.closed:
                    self._dispatch(frame)
                del frame
        except Exception as exc:
            self.close(exc)
        finally:
            self.close()

    def _response(self, frame: ProxyResponse) -> Any:
        target = queue.NamedQueueResponse() if self.protocol == "QueueService" else topic.TopicServiceResponse()
        return unpack(frame.message, target)

    def _dispatch(self, frame: ProxyResponse) -> None:
        if frame.HasField("heartbeat"):
            return
        if frame.id == 0:
            event = self._response(frame)
            if not event.type:
                raise ValueError("Unexpected unsolicited service result")
            if self.on_event:
                self.on_event(event)
            return
        call = self._pending.get(frame.id)
        if call is None or call.future.done():
            # Includes delayed replies for a cancelled or timed-out request.
            return
        if frame.HasField("message"):
            self._buffer(call, frame)
            return
        self._retire(frame.id)
        if frame.HasField("error"):
            call.future.set_exception(RemoteError(frame.error.message))
        elif not frame.HasField("complete") or (call.result is None) != call.empty:
            call.future.set_exception(ValueError("Incomplete messaging response"))
        else:
            call.future.set_result(call.result)

    def _buffer(self, call: _Call, frame: ProxyResponse) -> None:
        if self._bytes + frame.ByteSize() > _MAX_BYTES:
            call.future.set_exception(BufferError("Messaging response limit exceeded"))
            return
        result = self._response(frame)
        actual = result.queueId if self.protocol == "QueueService" else result.proxyId
        if result.type or call.result is not None or (call.target and actual != call.target):
            raise ValueError("Unexpected messaging response")
        call.result = result
        call.size = frame.ByteSize()
        self._bytes += call.size

    def close(self, cause: Exception | None = None) -> None:
        if self.closed:
            return
        self._error = cause or ConnectionError(f"{self.protocol} stream closed")
        self._ready.set()
        self._owner._retained.discard(self)
        self._rpc.cancel()
        for task in (self._reader, self._writer):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        for key, call in list(self._pending.items()):
            self._retire(key)
            if not call.future.done():
                call.future.set_exception(self._error)
        if self.on_close:
            self.on_close()
