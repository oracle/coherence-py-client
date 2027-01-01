# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise projected subscriptions through both cache response readers."""

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from coherence import Extractors, Filters, NamedMap, ProjectedEvent, ProjectionSubscription, pof
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.extractor import ChainedExtractor, UniversalExtractor
from coherence.filter import MapEventFilter
from coherence.messages_pb2 import MapEventResponse
from coherence.proxy_service_messages_v1_pb2 import ProxyResponse
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_subscriptions import Wire

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=[(0, "json"), (1, "json"), (0, "pof"), (1, "pof")])
async def wire(request: pytest.FixtureRequest) -> AsyncIterator[Wire]:
    version, fmt = request.param
    transport = Wire(version, PofSerializer() if fmt == "pof" else JSONSerializer())
    transport.cache.__class__ = NamedCacheClientV1 if version else NamedCacheClient
    transport.cache._events_manager = transport.manager
    transport.cache._session._ready_enabled = True
    transport.cache._session._ready_timeout_seconds = 2
    transport.cache._session._wait_for_ready = AsyncMock()
    try:
        if not version:
            await transport.change(transport.manager._ensure_stream())
        yield transport
        transport.check_idle()
    finally:
        await transport.close()


def assert_selector(wire: Wire, data: bytes) -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/ProjectionFixtures.hex"
    frames = {fmt: bytes.fromhex(value) for _, fmt, value in (line.split() for line in path.read_text().splitlines())}
    if wire.serializer.format == "pof":
        assert data == frames["pof"]
        return
    # Python uses the short aliases, empty params and the implicit VALUE target.
    expected = json.loads(frames["json"][1:])
    actual = json.loads(data[1:])
    assert data[0] == frames["json"][0]
    for control in (
        actual["filter"],
        actual["filter"]["filter"],
        *[actual["transformer"][side] for side in ("extractorNew", "extractorOld")],
    ):
        control["@class"] = "util." + control["@class"]
    for side in ("extractorNew", "extractorOld"):
        part = actual["transformer"][side]
        assert part.pop("params") is None
        part["target"] = 0
    assert actual == expected


def push(wire: Wire, *ids: int, key: bytes | None = None, old: bytes = b"", new: bytes = b"") -> None:
    event = MapEventMessage if wire.version else MapEventResponse
    message = event(
        id=2,
        key=wire.serializer.serialize_key("a") if key is None else key,
        filterIds=ids,
        transformationState=event.TRANSFORMED,
        oldValue=old,
        newValue=new,
        synthetic=True,
    )
    if isinstance(message, MapEventMessage):
        message.expired = True
    wire.push(message)


async def test_projected_wire_ack_share_retry_and_metadata(wire: Wire) -> None:
    received: asyncio.Queue[ProjectedEvent[str, Any]] = asyncio.Queue()
    extractor = UniversalExtractor("length()")
    task = asyncio.create_task(NamedMap.listen_projected(wire.cache, extractor, received.put_nowait))
    request = await wire.next()
    assert request.subscribe and not request.lite and not request.priming and not task.done()
    assert_selector(wire, request.filter)
    extractor.name = "changed"
    fid = request.filterId
    zero = pof.Int32(0) if wire.serializer.format == "pof" else 0
    await wire.event(fid)  # An ordinary event must never reach a projected callback.
    push(wire, fid, fid, old=wire.serializer.serialize(None), new=wire.serializer.serialize(zero))
    event = await asyncio.wait_for(received.get(), 1)
    assert isinstance(event, ProjectedEvent)
    assert (event.name, event.key, event.type.value, event.old, event.new) == ("events", "a", "update", None, zero)
    assert event.synthetic and not event.priming and event.expired is (True if wire.version else None)
    assert not task.done()
    wire.respond(request)
    first = await task
    assert isinstance(first, ProjectionSubscription)

    async def sibling(event: ProjectedEvent[str, Any]) -> None:
        await received.put(event)

    second = await NamedMap.listen_projected(
        wire.cache, Extractors.extract("length()"), sibling, predicate=Filters.always()
    )
    await first.close()
    assert first.closed and not second.closed
    wire.check_idle()
    rejected = await wire.change(second.close(), fail=True)
    assert not rejected.subscribe and rejected.filter == request.filter and rejected.filterId == fid
    assert not second.closed
    push(wire, fid, key=b"")
    push(wire, fid, old=b"invalid")
    push(wire, fid, new=wire.serializer.serialize(False))
    event = await asyncio.wait_for(received.get(), 1)
    assert event.old is None and event.new is False and received.empty()
    removed = await wire.change(second.close())
    assert not removed.subscribe and removed.filter == request.filter and removed.filterId == fid
    await second.close()
    assert second.closed and not wire.manager._filter_map


async def test_projection_frozen_through_stream_loss(wire: Wire) -> None:
    predicate: Any = Filters.equals(Extractors.identity(), "hello")
    extractor = UniversalExtractor("length()")
    received: asyncio.Queue[Any] = asyncio.Queue()
    task = asyncio.create_task(
        NamedMap.listen_projected(wire.cache, extractor, received.put_nowait, predicate=predicate)
    )
    request = await wire.next()
    wire.respond(request)
    subscription = await task
    predicate.value = "changed"
    extractor.name = "changed"
    if wire.version:
        wire.session.format = wire.serializer.format
        wire.handler._proxy_stub = MagicMock()
        wire.handler._proxy_stub.subChannel.side_effect = lambda **kwargs: MagicMock(
            write=wire.write, read=wire.inbox.get
        )
        wire.cache._ensure_cache = AsyncMock(side_effect=wire.handler._ensure_stream)

    wire.manager._disconnect()
    recovery = asyncio.create_task(wire.manager._reconnect())
    if wire.version:
        init = await asyncio.wait_for(wire.writes.get(), 1)
        reply = ProxyResponse(id=init.id)
        reply.init.protocolVersion = 1
        wire.inbox.put_nowait(reply)
    else:
        wire.respond(await wire.next())
    restored = await wire.next()
    assert restored.subscribe and restored.filter == request.filter and restored.filterId != request.filterId
    wire.respond(restored)
    await recovery
    push(wire, request.filterId, new=wire.serializer.serialize("stale"))
    push(wire, restored.filterId, new=wire.serializer.serialize("current"))
    assert (await asyncio.wait_for(received.get(), 1)).new == "current"
    removed = await wire.change(subscription.close())
    assert removed.filterId == restored.filterId and removed.filter == request.filter


async def test_projection_validation_and_rejected_registration(wire: Wire) -> None:
    def callback(event: ProjectedEvent[Any, Any]) -> None:
        raise AssertionError("Unexpected callback")

    for extractor in (
        Extractors.key(),
        Extractors.pof(1),
        Extractors.extract("a,b"),
        Extractors.extract("substring", [1]),
        ChainedExtractor([]),
        ChainedExtractor([Extractors.key(), Extractors.identity()]),
        UniversalExtractor("()"),
        UniversalExtractor("bad("),
        UniversalExtractor("bad(1)"),
        object(),
    ):
        with pytest.raises(ValueError, match="projection"):
            await NamedMap.listen_projected(wire.cache, extractor, callback)
    for predicate in (
        MapEventFilter(7),
        Filters.associated_with(Filters.always(), "key"),
        Filters.equals("length()", 5),
    ):
        with pytest.raises(ValueError):
            await NamedMap.listen_projected(wire.cache, Extractors.identity(), callback, predicate=predicate)
    with pytest.raises(TypeError, match="callback"):
        await NamedMap.listen_projected(wire.cache, Extractors.identity(), None)
    wire.check_idle()
    denied = await wire.change(
        NamedMap.listen_projected(wire.cache, Extractors.extract("owner.length()"), callback), fail=True
    )
    assert denied.subscribe and not wire.manager._filter_map
    task = asyncio.create_task(NamedMap.listen_projected(wire.cache, Extractors.identity(), callback))
    wire.respond(await wire.next())
    sub = await task
    wire.manager._close()
    assert sub.closed
    await sub.close()


async def test_projection_cancel_before_ack_compensates_and_preserves_sibling(wire: Wire) -> None:
    seen: asyncio.Queue[Any] = asyncio.Queue()
    task = asyncio.create_task(NamedMap.listen_projected(wire.cache, Extractors.identity(), seen.put_nowait))
    sibling = await wire.next()
    wire.respond(sibling)
    kept = await task
    task = asyncio.create_task(NamedMap.listen_projected(wire.cache, Extractors.extract("length()"), seen.put_nowait))
    cancelled = await wire.next()
    task.cancel()
    remove = await wire.next()
    assert not remove.subscribe and (remove.filterId, remove.filter) == (cancelled.filterId, cancelled.filter)
    wire.respond(cancelled)
    wire.respond(remove)
    with pytest.raises(asyncio.CancelledError):
        await task
    push(wire, cancelled.filterId, new=wire.serializer.serialize("stale"))
    push(wire, sibling.filterId, new=wire.serializer.serialize("kept"))
    assert (await asyncio.wait_for(seen.get(), 1)).new == "kept"
    await wire.change(kept.close())
