# Copyright (c) 2026, 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Opt-in, independently cancellable get calls over bounded remote GetAll batches."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import Context
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Generic, Sequence, TypeVar

from google.protobuf.message import Message

from . import _extend_operations as op
from . import _extend_trace as trace
from . import cache_service_messages_v1_pb2 as pb
from ._cache_rpc import read_response, unary
from ._expiry import CacheServiceInfo
from ._extend_wire import GET_ALL
from ._messaging import pack, timeout, unpack
from .common_messages_v1_pb2 import BinaryKeyAndValue, CollectionOfBytesValues
from .messages_pb2 import GetAllRequest
from .proxy_service_messages_v1_pb2 import ProxyRequest
from .proxy_service_v1_pb2_grpc import ProxyServiceStub
from .serialization import Serializer
from .util import CacheIdTransformer, ResponseTransformer, StreamingDispatcher

if TYPE_CHECKING:
    from .client import NamedCacheClientV1, _NearCacheClient

K = TypeVar("K")
V = TypeVar("V")
_Headers = tuple[tuple[str, str | bytes], ...]


@dataclass(frozen=True, slots=True)
class ReadResult(Generic[V]):
    """One detached result. A stored null is present even when value is None."""

    present: bool
    value: V | None


@dataclass(frozen=True, slots=True)
class _Slot:
    identity: bytes
    frame: bytes
    deadline: float
    target: op.Key | None


@dataclass(eq=False, slots=True)
class _Batch:
    headers: _Headers | None
    origin: trace.Trace | None = None
    slots: dict[asyncio.Future[bytes | None], _Slot] = field(default_factory=dict)
    timer: asyncio.TimerHandle | None = None
    task: asyncio.Task[None] | None = None


def _limits(max_size: int, delay_millis: int) -> tuple[int, float]:
    if type(max_size) is not int or not 1 <= max_size <= StreamingDispatcher._MAX_BUFFERED_RESULTS:
        raise ValueError("max_size must be between 1 and 1024")
    if type(delay_millis) is not int or not 1 <= delay_millis < 2**31:
        raise ValueError("delay_millis must be a positive signed int32")
    return max_size, delay_millis / 1000


class _Row(ResponseTransformer[BinaryKeyAndValue]):
    def __init__(self, serializer: Serializer, cache_id: int):
        super().__init__(serializer)
        self._cache_id = cache_id

    def transform(self, response: pb.NamedCacheResponse) -> BinaryKeyAndValue:
        if response.type != pb.Message or response.cacheId not in (0, self._cache_id):
            raise ValueError("Unexpected bundled response")
        return unpack(response.message, BinaryKeyAndValue())


@dataclass(frozen=True, slots=True)
class _Private:
    rpc: Any
    request_id: int
    target: int
    expiry: CacheServiceInfo


@asynccontextmanager
async def _private_cache(cache: NamedCacheClientV1[Any, Any], headers: _Headers) -> AsyncIterator[_Private]:
    # v1 metadata belongs to the entire stream. Never attach a caller's
    # headers to the shared stream or reuse its stream-local cache ID.
    from .client import _initialize_subchannel

    rpc = ProxyServiceStub(cache.session.channel).subChannel(
        metadata=headers, wait_for_ready=cache.session._ready_enabled
    )
    try:
        init = await _initialize_subchannel(cache.session, rpc)
        ensure = pb.NamedCacheRequest(type=pb.EnsureCache, message=pack(pb.EnsureCacheRequest(cache=cache.name)))
        target = await unary(rpc, init.id + 1, ensure, CacheIdTransformer(cache._serializer))
        info = CacheServiceInfo._v1(init.init.proxyMemberUuid, cache.session.options.verified_v1_expiry)
        yield _Private(rpc, init.id + 2, target, info)
    finally:
        rpc.cancel()


async def _stream_rows(
    cache: NamedCacheClientV1[Any, Any],
    operation: pb.NamedCacheRequestType,
    body: Message,
    accept: Callable[[bytes, bytes], None],
    private: _Private | None = None,
) -> None:
    if private is not None:
        request = pb.NamedCacheRequest(type=operation, cacheId=private.target, message=pack(body))
        await private.rpc.write(ProxyRequest(id=private.request_id, message=pack(request)))
        decoder = _Row(cache._serializer, private.target)
        while True:
            frame = await read_response(private.rpc, private.request_id)
            if frame.HasField("complete"):
                return
            row = decoder.transform(unpack(frame.message, pb.NamedCacheResponse()))
            accept(row.key, row.value)

    factory = cache._request_factory
    request = factory._create_named_cache_request(body, operation)
    dispatcher = StreamingDispatcher(
        factory.request_timeout, factory.create_proxy_request(request), _Row(cache._serializer, request.cacheId)
    )
    try:
        await dispatcher.dispatch(cache._stream_handler)
        async for row in dispatcher:
            accept(row.key, row.value)
    finally:
        await dispatcher.aclose()


class ReadBundler(Generic[K, V]):
    """A read-only handle created by cache.read_bundler() or cache.encoded().read_bundler().

    Each GetAll covers up to max_size callers, including duplicates. The
    collection window starts with the first caller. A dispatched batch never
    admits more callers, even if the same key is requested again.
    """

    def __init__(self, cache: _NearCacheClient[K, Any], serializer: Serializer, max_size: int, delay_millis: int):
        from ._extend_client import _ExtendCache

        self._cache = cache
        self._native = cache if isinstance(cache, _ExtendCache) else None
        self._serializer = serializer
        self._size, self._delay = _limits(max_size, delay_millis)
        self._pending: _Batch | None = None
        self._active: set[_Batch] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._check()
        cache._bundlers.add(self)

    @property
    def closed(self) -> bool:
        return self._closed or not self._cache.active or self._cache.session.closed

    def _check(self, deadline: float | None = None) -> None:
        if self.closed:
            raise RuntimeError("Read bundler closed")
        if deadline is not None and deadline <= asyncio.get_running_loop().time():
            raise TimeoutError()

    async def get(
        self, key: K, *, deadline: float | None = None, metadata: Sequence[tuple[str, str | bytes]] | None = None
    ) -> ReadResult[V]:
        """Read with an optional absolute event-loop deadline and private gRPC metadata.

        The default request timeout includes serialization, collection and
        delivery. Cancelling one caller does not cancel its peers.
        """
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + timeout(self._cache.session)
        if not math.isfinite(deadline):
            raise ValueError("Expected a finite deadline")
        self._check(deadline)
        if self._native is not None and metadata is not None:
            raise ValueError("Extend does not accept gRPC metadata")
        frame = self._serializer.serialize_key(key)
        target = op.Key.from_frame(self._serializer, key, frame) if self._native is not None else None
        identity = self._serializer._key_identity(frame)
        headers = None if metadata is None else tuple((k, v) for k, v in metadata)
        self._check(deadline)
        origin = trace.current() if self._native is not None else None
        isolated = headers is not None or origin is not None
        batch = None if isolated else self._pending
        # A busy event loop may have ready tasks queued ahead of a due timer.
        if batch is not None and batch.timer is not None and batch.timer.when() <= loop.time():
            self._seal(batch)
            batch = None
        if batch is None:
            batch = _Batch(headers, origin)
            self._active.add(batch)
            if not isolated:
                self._pending = batch
                batch.timer = loop.call_later(self._delay, self._seal, batch, context=Context())
        future: asyncio.Future[bytes | None] = loop.create_future()
        batch.slots[future] = _Slot(identity, frame, deadline, target)
        if isolated or len(batch.slots) == self._size:
            self._seal(batch)
        try:
            async with asyncio.timeout_at(deadline):
                data = await future
            self._check(deadline)
            # Decode in the caller's context, once per caller, only after a
            # successful terminal. One bad value cannot poison sibling reads.
            value = None if data is None else self._serializer.deserialize(data)
            self._check(deadline)
            return ReadResult(data is not None, value)
        finally:
            del batch.slots[future]
            if not batch.slots:
                self._discard(batch)

    def _seal(self, batch: _Batch) -> None:
        if batch is self._pending:
            self._pending = None
        if batch.timer is not None:
            batch.timer.cancel()
        # A shared RPC must not inherit a particular caller's timeout or
        # application ContextVars. Metadata-bearing calls have their own RPC.
        task = asyncio.create_task(self._dispatch(batch), context=Context())
        batch.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard, context=Context())

    def _discard(self, batch: _Batch) -> None:
        self._active.discard(batch)
        if self._pending is batch:
            self._pending = None
        if batch.timer is not None:
            batch.timer.cancel()
        if batch.task is not None and not batch.task.done():
            batch.task.cancel()

    @staticmethod
    def _live(batch: _Batch) -> list[_Slot]:
        now = asyncio.get_running_loop().time()
        slots = []
        for future, slot in batch.slots.items():
            if not future.done():
                if slot.deadline <= now:
                    future.set_exception(TimeoutError())
                else:
                    slots.append(slot)
        return slots

    def _get_all(self, slots: list[_Slot]) -> op.Request[op.Page]:
        targets: dict[bytes, op.Key] = {}
        for slot in slots:
            assert slot.target is not None
            if targets.setdefault(slot.identity, slot.target) != slot.target:
                raise ValueError("Conflicting routes for the same Extend key")
        return op.Traversal(self._serializer, GET_ALL, op.selection(tuple(targets.values())), targets).request()

    async def _dispatch(self, batch: _Batch) -> None:
        from .client import _wait_for_cache, request_timeout

        loop = asyncio.get_running_loop()
        end = max((slot.deadline for future, slot in batch.slots.items() if not future.done()), default=loop.time())
        try:
            # Give readiness the longest remaining budget. Each caller still
            # owns its individual timeout and can leave at any point.
            self._check(end)
            async with asyncio.timeout_at(end), request_timeout(end - loop.time()):
                if self._native is not None:
                    with trace.scope(batch.origin):
                        page = await self._native._bundle(end, lambda: self._live(batch), self._get_all)
                    rows = dict(page.rows)
                else:
                    await _wait_for_cache(self._cache)
                    keys: dict[bytes, bytes] = {}
                    for slot in self._live(batch):
                        keys.setdefault(slot.identity, slot.frame)
                    if not keys:
                        return
                    rows = await self._read(keys, batch.headers)
            self._check()
        except (Exception, asyncio.CancelledError) as error:
            failure = ConnectionError("Bundled read cancelled") if isinstance(error, asyncio.CancelledError) else error
            for future in batch.slots:
                if not future.done():
                    future.set_exception(failure)
            return
        for future, slot in batch.slots.items():
            if not future.done():
                future.set_result(rows.get(slot.identity))

    async def _read(self, keys: dict[bytes, bytes], headers: _Headers | None) -> dict[bytes, bytes]:
        from .client import NamedCacheClient, NamedCacheClientV1

        rows: dict[bytes, bytes] = {}

        def accept(key: bytes, value: bytes) -> None:
            identity = self._serializer._key_identity(key)
            if identity not in keys or identity in rows or not value:
                raise ValueError("Unexpected, duplicate or incomplete bundled row")
            rows[identity] = value

        cache = self._cache
        if isinstance(cache, NamedCacheClientV1):
            body = CollectionOfBytesValues(values=keys.values())
            if headers is not None:
                async with _private_cache(cache, headers) as private:
                    self._check()
                    await _stream_rows(cache, pb.GetAll, body, accept, private)
            else:
                await _stream_rows(cache, pb.GetAll, body, accept)
        else:
            assert isinstance(cache, NamedCacheClient)
            request0 = GetAllRequest(
                scope=cache.session.scope, cache=cache.name, format=self._serializer.format, key=keys.values()
            )
            rpc = cache._client_stub.getAll(request0, metadata=headers)
            try:
                async for entry in rpc:
                    accept(entry.key, entry.value)
            finally:
                rpc.cancel()
        return rows

    def _retire(self) -> None:
        self._closed = True
        self._cache._bundlers.discard(self)
        for batch in tuple(self._active):
            for future in batch.slots:
                if not future.done():
                    future.set_exception(RuntimeError("Read bundler closed"))
            self._discard(batch)

    async def close(self) -> None:
        """Cancel outstanding reads without releasing the source cache."""
        self._retire()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def __aenter__(self) -> ReadBundler[K, V]:
        self._check()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()
