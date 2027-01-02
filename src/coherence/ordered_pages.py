# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Forward ordered entry pages on one dedicated CacheService 3 stream."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, Self, TypeVar

import grpc
from google.protobuf.message import Message

from . import cache_service_messages_v1_pb2 as pb
from ._messaging import RemoteError, pack, timeout, unpack
from ._query_keys import query_keys
from .cache_service_messages_v1_pb2 import QueryPageDefinition as Definition
from .comparator import Comparator
from .entry import MapEntry
from .filter import Filter, _PageFilter
from .proxy_service_messages_v1_pb2 import ProxyRequest, ProxyResponse
from .proxy_service_v1_pb2_grpc import ProxyServiceStub
from .serialization import _BulkKeys
from .util import QueryIterator, RequestFactoryV1

if TYPE_CHECKING:
    from .client import NamedCacheClientV1

K = TypeVar("K")
V = TypeVar("V")
_TARGETS = {"key": Definition.Key, "value": Definition.Value, "entry": Definition.Entry}


def _limit(name: str, value: int, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


class OrderedQueryPages(QueryIterator[list[MapEntry[K, V]]]):
    """Single-consumer traversal created by :meth:`NamedMap.ordered_pages`.

    Use ``async with`` or call ``aclose()`` when stopping early. Each successful
    fetch returns a nonempty list of entries. Concurrent writes can move an
    entry across the anchor, so a key can appear again or be missed. A failed
    fetch ends the traversal. No request is retried.
    """

    def __init__(
        self,
        cache: NamedCacheClientV1[K, V],
        size: int,
        target: Literal["key", "value", "entry"],
        predicate: Filter | None,
        comparator: Comparator | None,
        descending: bool,
        byte_limit: int,
        timeout_millis: int,
    ) -> None:
        if not isinstance(target, str) or target not in _TARGETS:
            raise ValueError("Ordering target must be key, value or entry")
        if type(descending) is not bool:
            raise TypeError("descending must be a boolean")
        if target == "entry" and comparator is None:
            raise ValueError("Entry ordering requires a comparator")
        if comparator is not None and not isinstance(comparator, Comparator):
            raise TypeError("Expected a comparator")
        if isinstance(predicate, _PageFilter):
            raise ValueError("Numbered pages cannot be combined with ordered pages")
        if predicate is not None and not isinstance(predicate, Filter):
            raise TypeError("Expected a filter")
        definition = Definition(
            queryId=uuid.uuid4().bytes,
            target=_TARGETS[target],
            descending=descending,
            rowLimit=_limit("page_size", size, 1, 1000),
            byteLimit=_limit("byte_limit", byte_limit, 256, 1 << 20),
            timeoutMillis=_limit("timeout_millis", timeout_millis, 1, 30000),
        )
        codec = cache._serializer
        if predicate is not None:
            definition.filter = codec._serialize_predicate(predicate, query=True)
        if comparator is not None:
            definition.comparator = codec._serialize_comparator(comparator)
        if definition.ByteSize() > 65536:
            raise ValueError("Ordered query definition exceeds 64 KiB")
        self._keys = query_keys(codec, definition.filter)
        self._definition = definition
        self._cache = cache
        self._rpc: Any = None
        self._cache_id = 0
        self._request_id = 0
        self._ordinal = 0
        self._token = b""
        self._expires = 0
        self._closed = self._invalidated = self._busy = False
        self._guarded = cache.session.options.guarded_cache_operations is True

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if exc is None:
            await self.aclose()
        else:
            self._stop()

    def _stop(self) -> None:
        self._closed = True
        if self._rpc is not None:
            self._cache._ordered_pages.discard(self)
            if not self._cache._ordered_pages:
                self._cache._events_manager._gap_handlers.discard(self._cache._invalidate_pages)
            self._rpc.cancel()
            self._rpc = None

    def _invalidate(self) -> None:
        self._invalidated = True
        self._stop()

    def _check(self) -> None:
        if self._closed or not self._cache.active or self._cache.session.closed:
            raise ConnectionError("Ordered query closed or invalidated")

    @asynccontextmanager
    async def _operation(self) -> AsyncIterator[None]:
        self._busy = True
        try:
            async with asyncio.timeout(timeout(self._cache.session)):
                yield
        except BaseException as error:
            interrupted = self._closed
            self._stop()
            # grpc.aio also raises CancelledError when a lifecycle callback
            # cancels the RPC. Only propagate cancellation of the caller itself.
            task = asyncio.current_task()
            if interrupted and isinstance(error, asyncio.CancelledError) and task and not task.cancelling():
                raise ConnectionError("Ordered query closed or invalidated") from error
            raise
        finally:
            self._busy = False

    async def aclose(self) -> None:
        """Release the server query. During a fetch, cancel its dedicated RPC."""
        if self._closed:
            return
        if not self._busy and self._rpc is not None:
            async with self._operation():
                await self._release()
        self._stop()

    async def __anext__(self) -> list[MapEntry[K, V]]:
        if self._busy:
            raise RuntimeError("Ordered page request already active")
        if self._invalidated:
            raise ConnectionError("Ordered query invalidated")
        if self._closed:
            raise StopAsyncIteration
        async with self._operation():
            if self._rpc is None:
                await self._connect()
            rows = await self._fetch()
        if not rows:
            raise StopAsyncIteration
        return rows

    async def _connect(self) -> None:
        from .client import OperationNotSupportedError, _wait_for_cache

        cache = self._cache
        await _wait_for_cache(cache)
        self._check()
        session = cache.session
        self._rpc = ProxyServiceStub(session.channel).subChannel(wait_for_ready=session._ready_enabled)
        cache._ordered_pages.add(self)
        cache._events_manager._gap_handlers.add(cache._invalidate_pages)
        offered = 4 if self._guarded else 3
        init = RequestFactoryV1.init_sub_channel(session.scope, session.format, protocol_version=offered)
        self._request_id = init.id
        await self._rpc.write(init)
        header = await self._read()
        if header.HasField("init") and header.init.protocolVersion in (1, 2):
            raise OperationNotSupportedError("Ordered pages require CacheService protocol 3")
        if not header.HasField("init") or not 3 <= header.init.protocolVersion <= offered:
            raise ConnectionError("Invalid CacheService protocol 3 negotiation")
        if self._guarded and header.init.protocolVersion != 4:
            from .capabilities import CacheOperation, CapabilityError, CapabilityState

            raise CapabilityError(CacheOperation.ORDERED_PAGES, CapabilityState.UNKNOWN)
        await self._send(pb.EnsureCache, pb.EnsureCacheRequest(cache=cache.name))
        ensured = await self._message()
        if ensured.cacheId <= 0 or ensured.HasField("message"):
            raise ValueError("Invalid ordered query cache ID")
        self._cache_id = ensured.cacheId
        await self._complete()

    async def _read(self) -> ProxyResponse:
        self._check()
        while True:
            frame = await self._rpc.read()
            self._check()
            if frame is grpc.aio.EOF:
                raise ConnectionError("Ordered query stream ended before completion")
            if frame.id == 0 and frame.HasField("heartbeat"):
                continue
            # No subscriptions or sibling caches belong to this stream.
            if frame.id == 0 and frame.HasField("message"):
                event = unpack(frame.message, pb.NamedCacheResponse())
                if self._cache_id and event.cacheId == self._cache_id and event.type in (pb.Truncated, pb.Destroyed):
                    raise ConnectionError("Ordered query cache truncated or destroyed")
            if frame.id != self._request_id:
                raise ValueError("Unexpected ordered query response ID")
            if frame.HasField("error"):
                raise RemoteError(frame.error.message)
            return frame

    async def _send(self, operation: pb.NamedCacheRequestType, message: Message) -> None:
        self._check()
        request = pb.NamedCacheRequest(type=operation, message=pack(message))
        if self._guarded and operation == pb.QueryPage and not message.HasField("releaseQueryId"):
            from .capabilities import CacheOperation, _results, _wrapped

            identity = CacheOperation.ORDERED_PAGES
            await self._send(pb.CacheCapabilities, pb.CacheCapabilitiesRequest(operations=[identity]))
            response = await self._message()
            await self._complete()
            result = _results(response, self._cache_id, (identity,))[0]
            self._check()
            request.type = pb.ExecuteGuarded
            request.message.CopyFrom(_wrapped(identity, result, request.message))
        if self._cache_id:
            request.cacheId = self._cache_id
        self._request_id += 1
        await self._rpc.write(ProxyRequest(id=self._request_id, message=pack(request)))

    async def _message(self) -> pb.NamedCacheResponse:
        frame = await self._read()
        response = unpack(frame.message, pb.NamedCacheResponse())
        if response.type != pb.Message:
            raise ValueError("Unexpected ordered query response type")
        return response

    async def _complete(self) -> None:
        if not (await self._read()).HasField("complete"):
            raise ValueError("Expected ordered query completion")

    async def _release(self) -> None:
        await self._send(pb.QueryPage, pb.QueryPageRequest(releaseQueryId=self._definition.queryId))
        await self._complete()

    async def _fetch(self) -> list[MapEntry[K, V]]:
        definition = self._definition
        request = pb.QueryPageRequest(continuation=self._token) if self._token else pb.QueryPageRequest(open=definition)
        await self._send(pb.QueryPage, request)
        response = await self._message()
        if response.cacheId != self._cache_id or len(response.message.value) > definition.byteLimit:
            raise ValueError("Unexpected ordered query cache or response size")
        page: pb.QueryPageResponse = unpack(response.message, pb.QueryPageResponse())
        await self._complete()
        if (
            page.queryId != definition.queryId
            or page.ordinal != self._ordinal
            or page.rowLimit != definition.rowLimit
            or page.byteLimit != definition.byteLimit
            or len(page.entries) > definition.rowLimit
            or page.expiresAtMillis <= 0
            or self._expires
            and page.expiresAtMillis != self._expires
        ):
            raise ValueError("Invalid ordered page identity or limits")
        if page.end:
            if page.continuation:
                raise ValueError("Unexpected final page token")
        elif len(page.continuation) != 16 or page.continuation == self._token or not page.entries:
            raise ValueError("Invalid ordered page continuation")

        # Validate the entire page before invoking application decoders. A
        # changed rank can legitimately cause a key to reappear on another page.
        codec = self._cache._serializer
        keys = _BulkKeys(codec, self._keys)
        for row in page.entries:
            if not row.key or not row.value:
                raise ValueError("Missing ordered page key or value")
            keys.check(row.key)
        checked = _BulkKeys(codec, None)
        decoded: list[MapEntry[K, V]] = [
            MapEntry._from_wire(codec, row.key, row.value, keys=checked) for row in page.entries
        ]
        self._check()
        if page.end:
            await self._release()
            self._stop()
        else:
            self._ordinal += 1
            self._token = page.continuation
            self._expires = page.expiresAtMillis
        return decoded
