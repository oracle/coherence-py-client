# Copyright (c) 2026, 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Ordered, confirmation-only writes through one opt-in worker per handle."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from contextvars import Context
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, Sequence, TypeVar

from . import _extend_operations as op
from . import _extend_trace as trace
from . import cache_service_messages_v1_pb2 as pb
from ._cache_rpc import unary
from ._messaging import pack, timeout
from .bundle import _Headers, _limits, _Private, _private_cache, _stream_rows
from .common_messages_v1_pb2 import BinaryKeyAndValue, CollectionOfBytesValues
from .filter import Filters
from .messages_pb2 import Entry, InvokeAllRequest, PutAllRequest
from .near import _CacheMutation
from .processor import Processors
from .serialization import Serializer, _FrameSerializer
from .util import UnaryDispatcher

if TYPE_CHECKING:
    from .client import _NearCacheClient

K = TypeVar("K")
V = TypeVar("V")


class WriteOutcomeUnknown(ConnectionError):
    """A dispatched batch may have changed storage. Reconcile before writing again."""


@dataclass(eq=False, slots=True)
class _Write:
    key: bytes
    identity: bytes
    value: bytes | None
    expiry: int
    headers: _Headers | None
    deadline: float
    admitted: float
    result: asyncio.Future[None]
    target: op.Key | None
    origin: trace.Trace | None = None
    dispatched: bool = False

    @property
    def remove(self) -> bool:
        return self.value is None


class WriteBundler(Generic[K, V]):
    """Use cache.write_bundler() to group overlapping writes without prior values.

    A successful await confirms the batch, including removal of an absent
    key. Cancellation or timeout after dispatch can leave partial effects.
    Only this worker orders its own batches. Other writers can interleave.
    """

    def __init__(self, cache: _NearCacheClient[K, Any], serializer: Serializer, max_size: int, delay_millis: int):
        from ._extend_client import _ExtendCache

        self._size, self._delay = _limits(max_size, delay_millis)
        self._cache = cache
        self._native = cache if isinstance(cache, _ExtendCache) else None
        self._serializer = serializer
        self._capacity = asyncio.Semaphore(max_size)
        self._queue: deque[_Write] = deque()
        self._wake = asyncio.Event()
        self._budget: asyncio.Timeout | None = None
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self._current: list[_Write] = []
        self._sent = False
        self._check()
        cache._bundlers.add(self)

    @property
    def closed(self) -> bool:
        return self._closed or not self._cache.active or self._cache.session.closed

    def _check(self) -> None:
        if self.closed:
            raise RuntimeError("Write bundler closed")

    async def put(
        self,
        key: K,
        value: V,
        ttl: int | None = None,
        *,
        deadline: float | None = None,
        metadata: Sequence[tuple[str, str | bytes]] | None = None,
    ) -> None:
        """Confirm a put. Omitted TTL uses the cache default. Explicit zero uses the service default."""
        from .client import NamedCacheClientV1

        expiry = self._cache._default_expiry if ttl is None else ttl
        if type(expiry) is not int or not -1 <= expiry < 2**31:
            raise ValueError("TTL must be -1, zero or positive signed 32-bit milliseconds")
        if expiry and not isinstance(self._cache, NamedCacheClientV1) and self._native is None:
            from .capabilities import CacheOperation, _legacy_expiry

            _legacy_expiry(self._cache, expiry, CacheOperation.BULK_EXPIRY)
        if expiry and isinstance(self._cache, NamedCacheClientV1):
            if metadata is None:
                self._cache.cache_service_info._require(expiry, bulk=True)
            elif not any(m.bulk for m in self._cache.session.options.verified_v1_expiry):
                raise ValueError("gRPC v1 put_all cannot safely apply a nonzero TTL without a qualified proxy")
        await self._submit(key, value, False, expiry, deadline, metadata)

    async def remove(
        self, key: K, *, deadline: float | None = None, metadata: Sequence[tuple[str, str | bytes]] | None = None
    ) -> None:
        """Confirm removal if present, without reporting prior membership."""
        await self._submit(key, None, True, 0, deadline, metadata)

    async def _submit(
        self,
        key: K,
        value: V | None,
        remove: bool,
        expiry: int,
        deadline: float | None,
        metadata: Sequence[tuple[str, str | bytes]] | None,
    ) -> None:
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + timeout(self._cache.session)
        self._check()
        if not math.isfinite(deadline):
            raise ValueError("Expected a finite deadline")
        if deadline <= loop.time():
            raise TimeoutError()
        # Snapshot before waiting. Use the same loss checks as an explicit
        # bulk write and never key a Python dict by the original objects.
        if self._native is not None and metadata is not None:
            raise ValueError("Extend does not accept gRPC metadata")
        (frame,) = self._serializer.serialize_keys((key,))
        target = op.Key.from_frame(self._serializer, key, frame) if self._native is not None else None
        identity = self._serializer._key_identity(frame)
        data = None if remove else self._serializer.serialize(value)
        headers = None if metadata is None else tuple((k, v) for k, v in metadata)
        async with asyncio.timeout_at(deadline), self._capacity:
            self._check()
            now = loop.time()
            if now >= deadline:
                raise TimeoutError()
            origin = trace.current() if self._native is not None else None
            slot = _Write(frame, identity, data, expiry, headers, deadline, now, loop.create_future(), target, origin)
            self._queue.append(slot)
            self._wake.set()
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._run(), context=Context())
            try:
                await slot.result
            except asyncio.CancelledError as exc:
                if slot.dispatched:
                    raise exc from WriteOutcomeUnknown("Cancelled after Extend batch dispatch")
                raise
            finally:
                # A cancelled caller releases its capacity immediately. Never
                # retain its queued frame while a prior RPC is outstanding.
                if slot.result.cancelled():
                    if slot in self._queue:
                        self._queue.remove(slot)
                    self._wake.set()
                    # Avoid blocking the next batch on an abandoned
                    # readiness wait. Once sent, preserve ordering and
                    # fences through terminal completion or RPC timeout.
                    budget = self._budget
                    if (
                        budget is not None
                        and not self._sent
                        and not budget.expired()
                        and all(w.result.done() for w in self._current)
                    ):
                        budget.reschedule(loop.time())

    async def _collect(self) -> None:
        # Leave the first incompatible call at the front of the queue.
        # Sealing is final, even if a caller later times out during readiness.
        first = self._queue.popleft()
        self._current.append(first)
        if first.headers is not None or first.origin is not None:
            return
        end = first.admitted + self._delay
        seen = {first.identity}
        while len(self._current) < self._size:
            if not self._queue:
                if all(w.result.done() for w in self._current):
                    return
                self._wake.clear()
                try:
                    async with asyncio.timeout_at(end):
                        await self._wake.wait()
                except TimeoutError:
                    return
                continue
            item = self._queue[0]
            if (
                item.admitted >= end
                or item.headers is not None
                or item.origin is not None
                or item.remove != first.remove
                or item.expiry != first.expiry
                or item.identity in seen
            ):
                return
            seen.add(item.identity)
            self._current.append(self._queue.popleft())

    def _live(self) -> list[_Write]:
        now = asyncio.get_running_loop().time()
        active = []
        for item in self._current:
            if not item.result.done():
                if now >= item.deadline:
                    item.result.set_exception(TimeoutError())
                else:
                    active.append(item)
        return active

    def _fail(self, error: BaseException) -> None:
        for item in self._current:
            if item.result.done():
                continue
            if self._sent:
                failure = WriteOutcomeUnknown("Bundled write unconfirmed. Some mutations may have committed.")
                failure.__cause__ = error
                item.result.set_exception(failure)
            else:
                item.result.set_exception(error)

    async def _run(self) -> None:
        from .client import request_timeout

        try:
            while self._queue and not self.closed:
                await self._collect()
                try:
                    active = self._live()
                    if not active:
                        continue
                    end = max(item.deadline for item in active)
                    async with (
                        asyncio.timeout_at(end) as budget,
                        request_timeout(end - asyncio.get_running_loop().time()),
                    ):
                        self._budget = budget
                        with trace.scope(active[0].origin):
                            await self._dispatch(end, active[0].headers)
                    for item in self._live():
                        item.result.set_result(None)
                except asyncio.CancelledError as exc:
                    # Transport cancellation can also originate outside close().
                    if self._sent:
                        self._fail(exc)
                    self._retire()
                    raise
                except Exception as exc:
                    self._fail(exc)
                    if self._sent:
                        self._retire()
                        return
                finally:
                    self._budget = None
                    self._current.clear()
                    self._sent = False
        finally:
            self._current.clear()
            self._worker = None

    async def _dispatch(self, end: float, headers: _Headers | None) -> None:
        from .client import NamedCacheClientV1, _wait_for_cache

        if self._native is not None:
            await self._native._bundle(
                end, self._live, self._native_request, validate=self._validate_native, mark_sent=self._claim
            )
            return
        await _wait_for_cache(self._cache)
        self._check()
        if (
            isinstance(self._cache, NamedCacheClientV1)
            and self._cache.session.options.guarded_cache_operations is True
            and self._current[0].expiry
            and not self._current[0].remove
        ):
            await self._guarded_put(headers)
            return
        if headers is not None and isinstance(self._cache, NamedCacheClientV1):
            async with _private_cache(self._cache, headers) as private:
                await self._send(private)
        else:
            await self._send()

    async def _guarded_put(self, headers: _Headers | None) -> None:
        from .capabilities import CacheOperation, _control, _wrapped
        from .client import NamedCacheClientV1

        cache = self._cache
        assert isinstance(cache, NamedCacheClientV1)
        expiry = self._current[0].expiry
        ordinary = cache.cache_service_info
        ordinary._require(expiry, bulk=True)
        async with _control(cache, headers) as stream:
            stream.expiry._require(expiry, bulk=True)
            row = (await stream.probe((CacheOperation.BULK_EXPIRY,)))[0]
            self._check()
            if ordinary is not cache.cache_service_info:
                raise ConnectionError("Expiry permission changed before guarded bundle dispatch")
            batch = self._live()
            if not batch:
                return
            self._check_listener(batch[0])
            identities = tuple(item.identity for item in batch)
            if len(set(identities)) != len(identities):
                raise ValueError("Duplicate bundled key")
            body = pb.PutAllRequest(entries=[BinaryKeyAndValue(key=w.key, value=w.value) for w in batch], ttl=expiry)
            payload = _wrapped(CacheOperation.BULK_EXPIRY, row, pack(body))
            with _CacheMutation(cache, None, identities=identities):
                await stream.exchange(pb.ExecuteGuarded, payload, False, mutation=True, claim=self._claim)

    def _validate_native(self, version: int) -> None:
        from .client import OperationNotSupportedError

        self._check()
        first = self._current[0]
        # Check the actual connection after any rebind. The v10 profile
        # does not include PutAllWithExpiry (POF type 493).
        if first.expiry and version < 11:
            raise OperationNotSupportedError("Bundled expiry requires NamedCache 11 and PutAllWithExpiry")
        self._check_listener(first)

    def _claim(self) -> None:
        # A cancelled waiter can resume after the worker has advanced to
        # its next batch. Keep the dispatch decision with each caller.
        for item in self._current:
            if not item.result.done():
                item.dispatched = True
        self._sent = True

    def _native_request(self, batch: list[_Write]) -> op.Request[None]:
        keys = tuple(item.target for item in batch if item.target is not None)
        assert len(keys) == len(batch)
        first = batch[0]
        if not first.remove:
            return op.put_frames(keys, (w.value for w in batch if w.value is not None), first.expiry)

        return op.remove_frames(self._cache._serializer, keys, self._removal_agent())

    def _check_listener(self, first: _Write) -> None:
        from .client import OperationNotSupportedError

        if (
            not first.remove
            and isinstance(self._serializer, _FrameSerializer)
            and self._cache._events_manager._has_full_listener()
        ):
            raise OperationNotSupportedError("Use a separate handle without full listeners for encoded POF writes")

    async def _send(self, private: _Private | None = None) -> None:
        from .client import NamedCacheClientV1

        self._check()
        batch = self._live()
        if not batch:
            return
        first = batch[0]
        if first.expiry and isinstance(self._cache, NamedCacheClientV1):
            # The live stream can change during collection. Private metadata
            # requests have a different Init and their own stream-local ID.
            info = private.expiry if private is not None else self._cache.cache_service_info
            info._require(first.expiry, bulk=True)
        pending = {w.identity for w in batch}
        if len(pending) != len(batch):
            raise ValueError("Duplicate bundled key")
        self._check_listener(first)

        # Fence the original immutable wire identities in every front.
        with _CacheMutation(self._cache, None, identities=tuple(pending)):
            if first.remove:
                await self._remove_all(batch, private, pending)
            else:
                await self._put_all(batch, private)

    async def _put_all(self, batch: list[_Write], private: _Private | None) -> None:
        from .client import NamedCacheClient, NamedCacheClientV1

        cache = self._cache
        first = batch[0]
        if isinstance(cache, NamedCacheClient):
            entries = [Entry(key=w.key, value=w.value) for w in batch]
            put = PutAllRequest(
                scope=cache.session.scope,
                cache=cache.name,
                format=self._serializer.format,
                entry=entries,
                ttl=first.expiry,
            )
            self._sent = True
            await cache._client_stub.putAll(put, metadata=first.headers)
            return
        assert isinstance(cache, NamedCacheClientV1)
        body = pb.PutAllRequest(entries=[BinaryKeyAndValue(key=w.key, value=w.value) for w in batch], ttl=first.expiry)
        if private is not None:
            request = pb.NamedCacheRequest(type=pb.PutAll, cacheId=private.target, message=pack(body))
            self._sent = True
            await unary(private.rpc, private.request_id, request)
        else:
            factory = cache._request_factory
            dispatcher: UnaryDispatcher[None] = factory._unary(
                factory._create_named_cache_request(body, pb.PutAll), expiry=factory._qualified(first.expiry, bulk=True)
            )
            self._sent = True
            await dispatcher.dispatch(cache._stream_handler)

    def _removal_agent(self) -> bytes:
        # ConditionalRemove alone can omit successes. Nop supplies an
        # explicit result even when the target was already absent.
        processor = Processors.nop().and_then(Processors.conditional_remove(Filters.always()))
        return self._cache._serializer.serialize_control(processor)

    async def _remove_all(self, batch: list[_Write], private: _Private | None, pending: set[bytes]) -> None:
        from .client import NamedCacheClient, NamedCacheClientV1

        cache = self._cache
        agent = self._removal_agent()
        keys = [w.key for w in batch]

        def confirm(key: bytes, value: bytes) -> None:
            identity = cache._serializer._key_identity(key)
            if identity not in pending:
                raise ValueError("Unexpected or duplicate bundled removal key")
            pair = cache._serializer.deserialize_result(value)
            if type(pair) is not list or len(pair) != 2 or pair[0] is not True or pair[1] is not None:
                raise ValueError("Invalid bundled removal confirmation")
            pending.remove(identity)

        if isinstance(cache, NamedCacheClient):
            invoke = InvokeAllRequest(
                scope=cache.session.scope, cache=cache.name, format=self._serializer.format, processor=agent, keys=keys
            )
            self._sent = True
            stream = cache._client_stub.invokeAll(invoke, metadata=batch[0].headers)
            try:
                async for entry in stream:
                    confirm(entry.key, entry.value)
            finally:
                stream.cancel()
        else:
            assert isinstance(cache, NamedCacheClientV1)
            body = pb.ExecuteRequest(agent=agent, keys=pb.KeysOrFilter(keys=CollectionOfBytesValues(values=keys)))
            self._sent = True
            await _stream_rows(cache, pb.Invoke, body, confirm, private)
        if pending:
            raise ValueError("Missing bundled removal confirmations")

    def _retire(self) -> None:
        self._closed = True
        self._cache._bundlers.discard(self)
        self._fail(RuntimeError("Write bundler closed"))
        while self._queue:
            item = self._queue.popleft()
            if not item.result.done():
                item.result.set_exception(RuntimeError("Write bundler closed before dispatch"))
        if self._worker is not None and self._worker is not asyncio.current_task():
            self._worker.cancel()

    async def close(self) -> None:
        """Stop this worker. Dispatched writes may still take effect."""
        self._retire()
        if self._worker is not None:
            await asyncio.gather(self._worker, return_exceptions=True)

    async def __aenter__(self) -> WriteBundler[K, V]:
        self._check()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()
