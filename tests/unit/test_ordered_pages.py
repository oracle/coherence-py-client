# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Drive the ordered cursor one envelope at a time, including provisional pages."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import grpc
import pytest

from coherence import Extractors, Filters, OperationNotSupportedError, OrderedQueryPages
from coherence import cache_service_messages_v1_pb2 as pb
from coherence import request_timeout
from coherence._messaging import RemoteError, pack, unpack
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage, HeartbeatMessage
from coherence.comparator import ExtractorComparator
from coherence.event import MapLifecycleEvent
from coherence.filter import _PageFilter
from coherence.proxy_service_messages_v1_pb2 import InitResponse
from coherence.serialization import JSONSerializer, PofSerializer
from coherence.util import UnaryDispatcher
from tests.unit.test_messaging import Wire
from tests.unit.test_near_invalidation import session

pytestmark = pytest.mark.asyncio
TOKEN = bytes(range(16))


@pytest.fixture(params=["json", "pof"])
def cache(request: Any) -> Any:
    owner = session()
    owner.scope = "shop"
    owner.format = request.param
    return NamedCacheClientV1("products", owner, PofSerializer() if request.param == "pof" else JSONSerializer())


@pytest.fixture
def wire() -> Any:
    with patch("coherence.ordered_pages.ProxyServiceStub") as stub:
        rpc = Wire()
        stub.return_value.subChannel.return_value = rpc
        yield rpc
        assert stub.call_count <= 1


async def request(wire: Wire, cache: Any) -> tuple[int, Any]:
    init = await wire.sent.get()
    assert (init.init.scope, init.init.format) == ("shop", cache.session.format)
    assert (init.init.protocol, init.init.protocolVersion, init.init.supportedProtocolVersion) == ("CacheService", 3, 1)
    wire.respond(init.id, init=InitResponse(protocolVersion=3))
    ensure = await wire.sent.get()
    body = unpack(ensure.message, pb.NamedCacheRequest())
    assert body.type == pb.EnsureCache and not body.HasField("cacheId")
    assert unpack(body.message, pb.EnsureCacheRequest()).cache == "products"
    wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=45)))
    wire.respond(ensure.id, complete=Complete())
    identifier, query = await operation(wire, "open")
    assert identifier > ensure.id > init.id
    assert len(query.open.queryId) == 16
    return identifier, query.open


async def operation(wire: Wire, kind: str) -> tuple[int, Any]:
    frame = await wire.sent.get()
    body = unpack(frame.message, pb.NamedCacheRequest())
    assert body.cacheId == 45 and body.type == pb.QueryPage
    query = unpack(body.message, pb.QueryPageRequest())
    assert query.WhichOneof("operation") == kind
    return frame.id, query


def page(cache: Any, definition: Any, ordinal: int = 0, end: bool = False) -> pb.QueryPageResponse:
    response = pb.QueryPageResponse(
        queryId=definition.queryId,
        rowLimit=definition.rowLimit,
        byteLimit=definition.byteLimit,
        expiresAtMillis=2000000000000,
        ordinal=ordinal,
        end=end,
        continuation=b"" if end else TOKEN,
    )
    codec = cache._serializer
    response.entries.add(key=codec.serialize_key("a"), value=codec.serialize("x" if ordinal else None))
    return response


def send(wire: Wire, key: int, response: pb.QueryPageResponse) -> None:
    wire.respond(key, message=pack(pb.NamedCacheResponse(cacheId=45, message=pack(response))))


async def release(wire: Wire, definition: Any) -> None:
    key, closed = await operation(wire, "releaseQueryId")
    assert closed.releaseQueryId == definition.queryId
    wire.respond(key, complete=Complete())


async def test_frozen_controls_short_page_revisit_and_release(cache: Any, wire: Wire) -> None:
    order = ExtractorComparator(Extractors.identity())
    predicate = Filters.not_equals(Extractors.identity(), "z")
    codec = cache._serializer
    frozen = codec._serialize_predicate(predicate, query=True), codec._serialize_comparator(order)
    pages = cache.ordered_pages(
        3, target="entry", descending=True, comparator=order, filter=predicate, byte_limit=300, timeout_millis=800
    )
    assert isinstance(pages, OrderedQueryPages) and wire.sent.empty()
    order.extractor = Extractors.extract("other")
    predicate.value = "changed"
    async with asyncio.timeout(3), pages:
        first = asyncio.create_task(anext(pages))
        key, definition = await request(wire, cache)
        with pytest.raises(RuntimeError, match="already active"):
            await anext(pages)
        assert (definition.filter, definition.comparator) == frozen
        assert definition.target == pb.QueryPageDefinition.Entry and definition.descending
        assert (definition.rowLimit, definition.byteLimit, definition.timeoutMillis) == (3, 300, 800)
        send(wire, key, page(cache, definition))
        wire.respond(0, heartbeat=HeartbeatMessage())
        wire.respond(key, complete=Complete())
        assert [(r.key, r.value) for r in await first] == [("a", None)]
        final = asyncio.create_task(anext(pages))
        seq, query = await operation(wire, "continuation")
        assert seq > key and query.continuation == TOKEN
        send(wire, seq, page(cache, definition, 1, True))
        wire.respond(seq, complete=Complete())
        await release(wire, definition)
        assert [(r.key, r.value) for r in await final] == [("a", "x")]
        assert await anext(pages, None) is None
    assert wire.cancelled and wire.sent.empty() and not cache._ordered_pages and not cache._events_manager._gap_handlers


@pytest.mark.parametrize(
    "failure",
    [
        "id",
        "cache",
        "type",
        "query",
        "ordinal",
        "row",
        "bytes",
        "max_size",
        "overflow",
        "final_token",
        "token",
        "empty",
        "expiry",
        "duplicate",
        "foreign",
        "missing",
        "value",
        "extra",
        "no_data",
        "truncated",
        "destroyed",
        "error",
        "owner",
        "eof",
        "late_id",
    ],
)
async def test_fail_closed_before_app_decode(cache: Any, wire: Wire, failure: str) -> None:
    pages = cache.ordered_pages(
        2 if failure == "duplicate" else 1,
        target="value",
        byte_limit=256,
        filter=Filters.for_keys(Filters.always(), ["a", "b"]),
    )
    with patch.object(cache._serializer, "deserialize", side_effect=AssertionError("decoded")):
        async with asyncio.timeout(3):
            task = asyncio.create_task(anext(pages))
            key, definition = await request(wire, cache)
            data = page(cache, definition)
            codec = cache._serializer
            expected: type[Exception] = ValueError
            if failure == "query":
                data.queryId = b"x" * 16
            elif failure == "ordinal":
                data.ordinal = 1
            elif failure == "row":
                data.rowLimit = 100
            elif failure == "bytes":
                data.byteLimit += 1
            elif failure == "max_size":
                data.entries[0].value = b"x" * 256
            elif failure == "overflow":
                data.entries.add(key=codec.serialize("b"), value=codec.serialize(None))
            elif failure == "final_token":
                data.end = True
            elif failure == "token":
                data.continuation = TOKEN[:-1]
            elif failure == "empty":
                data.ClearField("entries")
            elif failure == "expiry":
                data.expiresAtMillis = 0
            elif failure == "duplicate":
                data.entries.add().CopyFrom(data.entries[0])
            elif failure == "foreign":
                data.entries[0].key = codec.serialize("c")
            elif failure == "missing":
                data.entries[0].key = b""
            elif failure == "value":
                data.entries[0].value = b""
            header = pb.NamedCacheResponse(cacheId=0 if failure == "cache" else 45, message=pack(data))
            if failure == "type":
                header.type = pb.Truncated
            if failure not in ("no_data", "owner"):
                wire.respond(key if failure != "id" else key + 1, message=pack(header))
            if failure == "extra":
                send(wire, key, data)
            if failure in ("error", "owner"):
                wire.respond(key, error=ErrorMessage(message="internal gRPC request failed"))
                expected = RemoteError
            elif failure in ("truncated", "destroyed"):
                expected = ConnectionError
                wire.respond(
                    0,
                    message=pack(
                        pb.NamedCacheResponse(cacheId=45, type=pb.Truncated if failure == "truncated" else pb.Destroyed)
                    ),
                )
            elif failure == "eof":
                wire.incoming.put_nowait(grpc.aio.EOF)
                expected = ConnectionError
            else:
                wire.respond(key if failure != "late_id" else key - 1, complete=Complete())
            with pytest.raises(expected):
                await task
            assert wire.cancelled and wire.sent.empty() and await anext(pages, None) is None


@pytest.mark.parametrize("version", [1, 2, 4])
async def test_no_fallback(cache: Any, wire: Wire, version: int) -> None:
    async with asyncio.timeout(3):
        task = asyncio.create_task(anext(cache.ordered_pages(1, target="key")))
        init = await wire.sent.get()
        wire.respond(init.id, init=InitResponse(protocolVersion=version))
        with pytest.raises(OperationNotSupportedError if version < 3 else ConnectionError):
            await task
        assert wire.cancelled and wire.sent.empty()
    with pytest.raises(OperationNotSupportedError):
        NamedCacheClient("old", session(), cache._serializer).ordered_pages(1, target="value")


async def test_admission(cache: Any, wire: Wire) -> None:
    for args in (
        {"page_size": 0},
        {"page_size": 1001},
        {"page_size": True},
        {"target": "entry"},
        {"target": "entries"},
        {"byte_limit": 255},
        {"byte_limit": 1048577},
        {"timeout_millis": 0},
        {"timeout_millis": 30001},
        {"descending": 1},
        {"filter": _PageFilter(Filters.always(), 1, 1, None)},
        {"comparator": object()},
        {"filter": Filters.equals(Extractors.identity(), "x" * 65536)},
    ):
        with pytest.raises((ValueError, TypeError)):
            cache.ordered_pages(**{"page_size": 1, "target": "key", **args})
    pages = cache.ordered_pages(1000, target="value", timeout_millis=30000)
    await pages.aclose()
    assert await anext(pages, None) is None and wire.sent.empty()


@pytest.mark.parametrize(
    "end", ["ack", "event", "gap", "destroy", "release", "early", "expired", "new_expiry", "same_token"]
)
async def test_committed_cursor_lifecycle(cache: Any, wire: Wire, end: str) -> None:
    async with asyncio.timeout(3):
        pages = cache.ordered_pages(2, target="key")
        task = asyncio.create_task(anext(pages))
        key, definition = await request(wire, cache)
        send(wire, key, page(cache, definition))
        wire.respond(key, complete=Complete())
        await task
        if end == "early":
            stop = asyncio.create_task(pages.aclose())
            await release(wire, definition)
            await stop
            await pages.aclose()
            assert await anext(pages, None) is None
        elif end in ("expired", "new_expiry", "same_token"):
            task = asyncio.create_task(anext(pages))
            seq, _ = await operation(wire, "continuation")
            if end == "expired":
                wire.respond(seq, error=ErrorMessage(message="Unknown or expired continuation"))
            else:
                data = page(cache, definition, 1, end == "new_expiry")
                if end == "new_expiry":
                    data.expiresAtMillis += 1
                send(wire, seq, data)
                wire.respond(seq, complete=Complete())
            with pytest.raises(RemoteError if end == "expired" else ValueError):
                await task
        else:
            if end == "ack":
                # Deliberately withhold the corresponding lifecycle event.
                with patch.object(UnaryDispatcher, "dispatch", new_callable=AsyncMock):
                    await cache.truncate()
            elif end == "gap":
                cache._events_manager._disconnect()
            elif end == "release":
                await cache.release()
            else:
                event = MapLifecycleEvent.DESTROYED if end == "destroy" else MapLifecycleEvent.TRUNCATED
                cache._internal_emitter.emit(event.value, cache.name)
            with pytest.raises(ConnectionError):
                await anext(pages)
        assert wire.cancelled and wire.sent.empty() and not cache._ordered_pages


@pytest.mark.parametrize("end", ["cancel", "timeout", "close", "gap"])
async def test_interrupted_fetch(cache: Any, wire: Wire, end: str) -> None:
    async with asyncio.timeout(3), request_timeout(0.2 if end == "timeout" else 2):
        pages = cache.ordered_pages(1, target="key")
        task = asyncio.create_task(anext(pages))
        key, definition = await request(wire, cache)
        send(wire, key, page(cache, definition))
        if end == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif end == "timeout":
            with pytest.raises(TimeoutError):
                await task
        else:
            if end == "close":
                await pages.aclose()
            else:
                cache._events_manager._disconnect()
            wire.respond(key, complete=Complete())
            with pytest.raises(ConnectionError):
                await task
        assert wire.cancelled and wire.sent.empty() and not cache._events_manager._gap_handlers


async def test_rpc_cancel_on_gap_is_not_caller_cancellation(cache: Any, wire: Wire) -> None:
    async with asyncio.timeout(3):
        pages = cache.ordered_pages(2, target="key")
        task = asyncio.create_task(anext(pages))
        key, definition = await request(wire, cache)
        send(wire, key, page(cache, definition))

        # grpc.aio raises CancelledError in a pending read on local RPC cancellation.
        async def interrupt() -> Any:
            cache._events_manager._disconnect()
            raise asyncio.CancelledError

        with patch.object(wire, "read", side_effect=interrupt):
            with pytest.raises(ConnectionError):
                await task
        assert wire.cancelled
        assert not task.cancelled() and wire.sent.empty()


async def test_final_page_waits_for_acknowledged_release(cache: Any, wire: Wire) -> None:
    async with asyncio.timeout(3):
        pages = cache.ordered_pages(1, target="key")
        task = asyncio.create_task(anext(pages))
        key, definition = await request(wire, cache)
        send(wire, key, page(cache, definition, end=True))
        wire.respond(key, complete=Complete())
        seq, closing = await operation(wire, "releaseQueryId")
        assert not task.done() and closing.releaseQueryId == definition.queryId
        wire.respond(seq, error=ErrorMessage(message="release failed"))
        with pytest.raises(RemoteError, match="release failed"):
            await task
        assert wire.cancelled and wire.sent.empty()
