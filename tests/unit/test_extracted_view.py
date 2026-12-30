# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check actual subscription and extraction messages, including incomplete v0 streams."""

import asyncio
from types import MethodType
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Extractors, Filters, NamedMap, ProjectedView, ViewCapacityError, pof
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, NamedCacheRequest, NamedCacheRequestType
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.filter import MapEventFilter, _EventProjection
from coherence.processor import ExtractorProcessor
from coherence.proxy_service_messages_v1_pb2 import ProxyRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_repair import Transport
from tests.unit.test_view import Source

pytestmark = pytest.mark.asyncio


class ExtractTransport(Transport):
    def __init__(self, version: int, serializer: Serializer):
        super().__init__(version, serializer)
        self.agents: list[bytes] = []

    def invoke(self, request: Any) -> Transport:
        self.agents.append(request.processor)
        return self.open(request)

    async def send_proxy_request(self, request: ProxyRequest) -> None:
        cache = NamedCacheRequest()
        assert request.message.Unpack(cache) and cache.type == NamedCacheRequestType.Invoke
        execute = ExecuteRequest()
        assert cache.message.Unpack(execute)
        self.agents.append(execute.agent)
        self.open(execute.keys)


class Extraction(Source):
    rows: ExtractTransport

    def __init__(self, version: int, serializer: Serializer):
        super().__init__(version, serializer)
        self.rows = ExtractTransport(version, serializer)
        self.cache = self.rows.cache
        self.cache.session._protocol_version = version
        self.cache._events_manager = self.manager
        client = NamedCacheClientV1 if version else NamedCacheClient
        self.cache._view_extract = MethodType(client._view_extract, self.cache)
        self.cache._view_key_frames = MethodType(client._view_key_frames, self.cache)
        self.cache._client_stub.keySet.side_effect = self.rows.open
        self.cache._client_stub.invokeAll.side_effect = self.rows.invoke
        self.cache._view_entries = AsyncMock(side_effect=AssertionError("fetched source values"))

    async def begin(self, **options: Any) -> asyncio.Task[ProjectedView[Any, Any, Any]]:
        extractor = Extractors.extract("customer.name")
        predicate = Filters.equals("active", True)
        task = asyncio.create_task(NamedMap.extracted_view(self.cache, predicate, extractor, **options))
        codec = self.rows.serializer
        for lite, selector in (
            (True, MapEventFilter(0x14, predicate)),
            (False, _EventProjection(predicate, extractor, 0x29)),
        ):
            request = await self.events.next()
            assert request.subscribe and request.lite == lite
            assert request.filter == codec.serialize_control(selector)
            assert not self.rows.sent.is_set()
            self.ids.append(request.filterId)
            self.events.respond(request)
        await self.query()
        # Mutation after registration must not change a later repair.
        predicate.value = False
        extractor.extractors.clear()
        return task

    async def expected(self, *keys: Any) -> None:
        if not self.rows.version:
            for key in keys:
                self.rows.rows.put_nowait(BytesValue(value=self.rows.serializer.serialize_key(key)))
            self.rows.finish()
            await self.query()
            assert self.rows.filters[-2] == self.rows.filters[-1]
        agent: ExtractorProcessor[Any] = ExtractorProcessor("customer.name")
        assert self.rows.agents[-1] == self.rows.serializer.serialize_control(agent)


@pytest_asyncio.fixture(params=[(v, codec) for v in (0, 1) for codec in (JSONSerializer, PofSerializer)])
async def source(request: pytest.FixtureRequest) -> AsyncIterator[Extraction]:
    version, codec = request.param
    src = Extraction(version, codec())
    try:
        if not version:
            await src.events.change(src.manager._ensure_stream())
        yield src
        src.check_idle()
    finally:
        await src.events.close()


async def test_frozen_extractor_requeries_untransformed_upsert(source: Extraction) -> None:
    codec = source.rows.serializer
    one, other = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (1, True)
    opening = await source.begin()
    await source.expected(one, other)
    source.rows.row(codec.serialize_key(one), b"")
    source.row(other, "Ada")
    source.rows.finish()
    view = await opening
    assert await view.contains_key(one) and await view.get(one) is None
    assert await view.get(other) == "Ada"
    await source.events.event(source.ids[1], key_value=one)
    await source.query()
    await source.expected(one)
    expected = Filters.for_keys(Filters.equals("active", True), [one])
    assert source.rows.filters[-1] == codec.serialize_control(expected, query=True)
    source.row(one, "Ann")
    assert await view.get(one) is None
    source.rows.finish()
    async with asyncio.timeout(2):
        while await view.get(one) != "Ann":
            await asyncio.sleep(0)
    assert await view.get(other) == "Ada"
    await source.close_view(view)


@pytest.mark.parametrize("error", ["unexpected", "duplicate", "terminal"])
async def test_reject_incomplete_scan(source: Extraction, error: str) -> None:
    opening = await source.begin()
    await source.expected("a")
    source.row("a", "one")
    if error == "terminal":
        source.rows.finish(RuntimeError("terminal failure"))
    elif error == "duplicate":
        source.row("a", "two")
        source.rows.finish()
    else:
        source.rows.row(b"", source.rows.serializer.serialize("missing key"))
        if not source.rows.version or source.rows.observers:
            source.rows.finish()
    await source.unsubscribe()
    with pytest.raises((RuntimeError, ValueError)):
        await opening


@pytest.mark.parametrize("error", ["omitted", "extra", "duplicate", "limit", "bytes"])
async def test_v0_companion_guards(error: str) -> None:
    src = Extraction(0, JSONSerializer())
    try:
        await src.events.change(src.manager._ensure_stream())
        task = await src.begin(max_entries=1, max_bytes=1 if error == "bytes" else 64)
        if error in ("omitted", "extra"):
            await src.expected("a")
            if error == "extra":
                src.row("b", "bad")
        else:
            for key in ("a", "a" if error == "duplicate" else "b"):
                src.rows.rows.put_nowait(BytesValue(value=src.rows.serializer.serialize_key(key)))
        src.rows.finish()
        await src.unsubscribe()
        with pytest.raises(ViewCapacityError if error in ("limit", "bytes") else ValueError):
            await task
        assert len(src.rows.agents) == int(error in ("omitted", "extra"))
        src.check_idle()
    finally:
        await src.events.close()


async def test_no_entry_only_extractors_or_methods(source: Extraction) -> None:
    for invalid in [Extractors.key(), Extractors.pof(0), "length()", "a,b"]:
        with pytest.raises(ValueError, match="extractor"):
            await NamedMap.extracted_view(source.cache, Filters.always(), invalid)
    assert not source.rows.filters


async def test_partial_repair_withdraws_then_extracts_again(source: Extraction) -> None:
    opening = await source.begin()
    await source.expected("a")
    source.row("a", "old")
    source.rows.finish()
    view = await opening
    index = await view.index()
    for key in ["a", *map(str, range(256))]:
        await source.events.event(source.ids[1], key_value=key)
    await source.query()
    await source.expected("a")
    source.row("a", "unpublished")
    source.rows.finish()
    await source.query()
    await source.expected("255")
    assert await view.get("a") == "old" and await index.keys("old") == ("a",)
    # A v0 proxy can omit the row and return clean EOF. V1 uses a terminal error.
    source.rows.finish(RuntimeError("denied") if source.rows.version else None)
    await source.query()
    assert index.closed and view.metrics.resident_entries == 0
    with pytest.raises(ConnectionError):
        await view.snapshot()
    await source.expected("a")
    source.row("a", "fresh")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("a") == "fresh" and view.metrics.resync_count == 1
    assert source.rows.filters[0] == source.rows.filters[-1]
    await source.close_view(view)


async def test_verification_reuses_extraction(source: Extraction) -> None:
    opening = await source.begin(verify_interval_seconds=0.1)
    await source.expected("a")
    source.row("a", "first")
    source.rows.finish()
    view = await opening
    await source.query()
    await source.expected("b")
    assert not view.ready and source.rows.filters[-1] == source.rows.filters[0]
    source.row("b", "verified")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("b") == "verified" and not await view.contains_key("a")
    await source.close_view(view)
