# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Control key query terminals independently of listener and gap acknowledgements."""

import asyncio
from types import MethodType
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Filters, KeyView, NamedMap, ViewStatus, pof
from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheRequestType, NamedCacheResponse
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.event import MapListener
from coherence.filter import MapEventFilter
from coherence.proxy_service_messages_v1_pb2 import ProxyRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_repair import Transport
from tests.unit.test_view import Source

pytestmark = pytest.mark.asyncio


class KeyTransport(Transport):
    async def send_proxy_request(self, request: ProxyRequest) -> None:
        cache = NamedCacheRequest()
        assert request.message.Unpack(cache) and cache.type == NamedCacheRequestType.QueryKeys
        await super().send_proxy_request(request)

    def key(self, frame: bytes) -> None:
        result = BytesValue(value=frame)
        if self.version:
            response = NamedCacheResponse()
            response.message.Pack(result)
            next(iter(self.observers.values()))._next(response)
        else:
            self.rows.put_nowait(result)


class Keys(Source):
    rows: KeyTransport

    def __init__(self, version: int, serializer: Serializer):
        super().__init__(version, serializer)
        self.rows = KeyTransport(version, serializer)
        self.cache = self.rows.cache
        self.cache._events_manager = self.manager
        client = NamedCacheClientV1 if version else NamedCacheClient
        self.cache._view_key_frames = MethodType(client._view_key_frames, self.cache)
        self.cache._client_stub.keySet.side_effect = self.rows.open
        self.cache.entries = self.cache._view_entries = AsyncMock(side_effect=AssertionError("Fetched values"))

    async def begin(self, **limits: Any) -> asyncio.Task[KeyView[Any, Any]]:
        opening = asyncio.create_task(NamedMap.key_view(self.cache, Filters.always(), **limits))
        for mask in (0x14, 0x09):
            request = await self.events.next()
            assert request.subscribe and request.lite
            assert request.filter == self.rows.serializer.serialize_control(MapEventFilter.from_mask(mask))
            assert not self.rows.sent.is_set()
            self.ids.append(request.filterId)
            self.events.respond(request)
        await self.query()
        return opening

    async def stop(self, view: KeyView[Any, Any]) -> None:
        closing = asyncio.create_task(view.close())
        await self.unsubscribe()
        await closing
        self.cache.entries.assert_not_called()
        assert view.status == ViewStatus.CLOSED


@pytest_asyncio.fixture(params=[(0, "json"), (1, "json"), (0, "pof"), (1, "pof")])
async def source(request: pytest.FixtureRequest) -> AsyncIterator[Keys]:
    version, fmt = request.param
    src = Keys(version, JSONSerializer() if fmt == "json" else PofSerializer())
    try:
        if not version:
            await src.events.change(src.manager._ensure_stream())
        yield src
        src.check_idle()
    finally:
        await src.events.close()


async def test_identity_bytes_and_redirty_during_load(source: Keys) -> None:
    codec = source.rows.serializer
    number = pof.Int32(1) if codec.format == "pof" else 1
    frames = list(map(codec.serialize_key, [True, number, "z"]))
    opening = await source.begin(max_entries=3, max_bytes=sum(map(len, frames)))
    for frame in frames:
        source.rows.key(frame)
    await source.events.event(source.ids[0], key_value="z")
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    assert not opening.done()
    selector = Filters.for_keys(Filters.always(), ["z"])
    assert source.rows.filters[-1] == codec.serialize_control(selector, query=True)
    source.rows.finish()
    view = await opening
    assert not hasattr(view, "get")
    assert await view.size() == 2 and not await view.contains_key("z")
    assert set(map(codec.serialize_key, await view.snapshot())) == set(frames[:2])
    assert set(map(codec.serialize_key, await view.select())) == set(frames[:2])
    assert await view.select(lambda key: type(key) is bool) == (True,)
    assert list(map(codec.serialize_key, await view.select(lambda key: type(key) is not bool))) == [frames[1]]
    assert not source.rows.sent.is_set()
    assert view.metrics.resident_bytes == sum(map(len, frames[:2]))
    assert view.metrics.pending_bytes == 0
    await source.stop(view)


@pytest.mark.parametrize("failure", ["duplicate", "empty", "wrong", "terminal", "cancel", "limit"])
async def test_no_partial_key_view(source: Keys, failure: str) -> None:
    frame = source.rows.serializer.serialize_key("a")
    opening = await source.begin(max_bytes=len(frame))
    source.rows.key(frame)
    error: type[BaseException] = ValueError
    if failure == "cancel":
        opening.cancel()
        error = asyncio.CancelledError
    elif failure == "terminal":
        source.rows.finish(ConnectionError("late failure"))
        error = ConnectionError
    elif failure == "limit":
        source.rows.key(source.rows.serializer.serialize_key("b"))
        error = BufferError
    elif failure == "wrong":
        source.rows.key(b"malformed")
    else:
        source.rows.key(frame if failure == "duplicate" else b"")
    await source.unsubscribe()
    with pytest.raises(error):
        await opening
    source.rows.assert_closed()


async def test_held_downgrade_withdraws_until_ack_and_fresh_scan(source: Keys) -> None:
    opening = await source.begin()
    source.rows.finish()
    view = await opening
    full = MapListener()
    target = MapEventFilter.from_mask(0x09)
    await source.events.change(source.manager._register_filter_listener(full, target))
    removing = asyncio.create_task(source.manager._remove_filter_listener(full, target))
    remove = await source.events.next()
    assert not remove.subscribe
    source.events.respond(remove)
    replacing = await source.events.next()
    assert replacing.subscribe and replacing.lite
    with pytest.raises(ConnectionError):
        await view.snapshot()
    assert len(source.rows.filters) == 1
    source.events.respond(replacing)
    await removing
    await source.query()
    source.rows.key(source.rows.serializer.serialize_key("missed"))
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.snapshot() == ("missed",)
    assert view.metrics.resync_count == 1
    await source.stop(view)


async def test_multiple_chunks_preserve_wire_membership_until_terminal(source: Keys) -> None:
    frame = source.rows.serializer.serialize_key
    opening = await source.begin(max_entries=2)
    source.rows.key(frame("old"))
    source.rows.finish()
    view = await opening
    # Deliver one complete turn of dirties before the worker can start.
    for key in ["old", *map(str, range(256))]:
        await source.manager._deliver(_notification(source, key))
    await source.query()
    source.rows.key(frame("0"))
    source.rows.finish()
    await source.query()
    assert await view.snapshot() == ("old",)
    assert view.metrics.pending_keys == 257
    await source.manager._deliver(_notification(source, "0"))
    source.rows.key(frame("255"))
    source.rows.finish()
    await source.query()
    assert await view.snapshot() == ("255",)
    source.rows.finish()
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)
    assert view.metrics.resident_bytes == len(frame("255"))
    await source.stop(view)


def _notification(source: Keys, key: str) -> Any:
    from coherence.messages_pb2 import MapEventResponse

    return MapEventResponse(
        id=1, key=source.rows.serializer.serialize_key(key), newValue=b"never decoded", filterIds=[source.ids[1]]
    )


async def test_local_key_selection(source: Keys) -> None:
    opening = await source.begin()
    codec = source.rows.serializer
    for key in ("zebra", "llama", "ant"):
        source.rows.key(codec.serialize_key(key))
    source.rows.finish()
    view = await opening
    assert await view.select(order_by=len) == ("ant", "llama", "zebra")
    async with view.changes(match=lambda k: len(k) < 4, max_pending=2) as selected:
        assert (await anext(selected)).key == "ant"
        assert (await anext(selected)).kind == "synchronized"
    await source.stop(view)
