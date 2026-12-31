# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""POF refresh delivery, read admission and listener ownership."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from coherence import CacheOptions, NearCacheOptions, PofFrame, Session
from coherence import _pof as pof
from coherence._near import Mutation
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.client import NamedCacheClient, NamedCacheClientV1, OperationNotSupportedError
from coherence.entry import MapEntry
from coherence.event import MapListener
from coherence.messages_pb2 import MapEventResponse
from coherence.serialization import PofSerializer
from tests.pof_types import NewAccount, new_context
from tests.unit.test_near_invalidation import session

pytestmark = pytest.mark.asyncio
UNKNOWN = PofFrame(bytes.fromhex("15939c010040"))
NULL = PofFrame(bytes.fromhex("1564"))
OLD = PofFrame(pof.encode("old"))
NEW = PofFrame(pof.encode("new"))


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def parent(request: Any) -> AsyncIterator[Any]:
    options = NearCacheOptions(mode="refresh", high_units_memory=32, ttl=60000)
    owner = session()
    owner.format = "pof"
    cache = request.param("orders", owner, PofSerializer(new_context()), CacheOptions(near_cache_options=options))
    manager = cache._events_manager
    manager._send = AsyncMock()
    await cache._post_create()
    (route,) = manager._filter_map.values()
    assert not route.options[0] and manager._has_full_listener()
    raw = cache.encoded()
    raw._get_remote = AsyncMock(return_value=OLD)
    cache.encoded = MagicMock(return_value=raw)
    try:
        yield cache
    finally:
        await cache.release()
        assert not cache._near_cache._fills and not cache._near_cache._active
        assert cache.near_cache_stats.bytes == cache.near_cache_stats.size == 0


async def send(cache: Any, key: Any = "a", data: bytes = NEW.data, kind: int = 2, **fields: Any) -> None:
    manager = cache._events_manager
    (fid,) = manager._filter_id_listener_group_map
    message: Any = MapEventMessage if isinstance(cache, NamedCacheClientV1) else MapEventResponse
    await manager._deliver(
        message(id=kind, key=cache._serializer.serialize_key(key), newValue=data, filterIds=[fid], **fields)
    )


async def test_limits_and_listener_ownership(parent: Any) -> None:
    with pytest.raises(ValueError, match="positive"):
        NearCacheOptions(mode="refresh", ttl=500)
    options = NearCacheOptions(mode="refresh", high_units=1)
    with pytest.raises(OperationNotSupportedError, match="POF"):
        await Session.get_cache(session(), "json", CacheOptions(near_cache_options=options))
    with pytest.raises(ValueError, match="Independent"):
        await parent.near(options)
    with pytest.raises(OperationNotSupportedError, match="full listeners"):
        await parent.encoded()._before_write()
    opts = NearCacheOptions(mode="refresh", encoded=True, high_units=1)
    owner = session()
    owner.format = "pof"
    handle: Any = type(parent)("raw", owner, PofSerializer(), CacheOptions(near_cache_options=opts))
    manager = handle._events_manager
    ack = asyncio.Event()

    async def wait_ack(*args: Any, **kwargs: Any) -> None:
        await ack.wait()

    manager._send = wait_ack
    creating = asyncio.create_task(handle._post_create())
    await asyncio.sleep(0)
    assert not creating.done() and handle._near_token() is None
    ack.set()
    await creating
    try:
        raw = handle.encoded()
        raw._get_remote = AsyncMock(return_value=OLD)
        await raw._before_write()
        listener: MapListener[Any, Any] = MapListener()
        await handle.add_map_listener(listener, lite=True)
        assert await raw.get("a") == OLD
        await send(handle, data=UNKNOWN.data)
        assert await raw.get("a") == UNKNOWN
        await send(handle, data=NULL.data)
        assert await raw.get("a") == NULL and handle.near_cache_stats.bytes == 6
        raw._get_remote.assert_awaited_once()
        full: MapListener[Any, Any] = MapListener()
        await handle.add_map_listener(full)
        with pytest.raises(OperationNotSupportedError):
            await raw._before_write()
        await handle.remove_map_listener(full)
        await raw._before_write()
        await send(handle, data=b"")
        assert not handle.near_cache_stats.size
    finally:
        await handle.release()


async def test_key_width_exact_frame_bytes_and_detachment(parent: Any) -> None:
    stats = parent.near_cache_stats
    a, b = pof.Int32(1), pof.Int64(1)
    await send(parent, a)
    assert stats.size == 0
    assert await parent.get(a) == await parent.get(b) == "old"
    await send(parent, b, bytes.fromhex("156a"))
    assert stats.bytes == 3 + len(OLD.data) + 3 + 2
    assert await parent.get(b) == parent._serializer.deserialize(bytes.fromhex("156a"))
    assert await parent.get(a) == "old"
    await send(parent, a, parent._serializer.serialize(NewAccount("EUR", 1, "x")))
    result = await parent.get(a)
    result.owner = "y"
    assert (await parent.get(a)).owner == "x"
    parent.encoded()._get_remote.assert_called()
    assert stats.hits == 4
    await send(parent, a, pof.encode("x" * 40))
    assert stats.size == 1 and stats.bytes == 5


async def test_ambiguous_or_missing_update_evicts(parent: Any) -> None:
    for fields in (
        dict(kind=1),
        dict(kind=3),
        dict(priming=True),
        dict(transformationState=MapEventMessage.TRANSFORMED),
        dict(data=b""),
        dict(data=b"broken"),
        dict(data=NULL.data),
    ):
        assert await parent.get("a") == "old"
        await send(parent, **fields)
        assert not parent.near_cache_stats.size
    parent.encoded()._get_remote = AsyncMock(side_effect=[NULL, None])
    assert await parent.get_or_default("a", "missing") is None
    assert await parent.get_or_default("a", "missing") == "missing"
    assert not parent.near_cache_stats.size


async def test_incompatible_event_rechecks_once_on_reader(parent: Any) -> None:
    stats = parent.near_cache_stats
    assert await parent.get("a") == "old"
    await send(parent, data=UNKNOWN.data)
    assert stats.bytes == 4 + len(UNKNOWN.data)
    assert await parent.get("a") == "old"
    assert (stats.hits, stats.misses) == (0, 2)
    await send(parent, data=UNKNOWN.data)

    async def rows() -> AsyncIterator[MapEntry[str, PofFrame]]:
        yield MapEntry("a", NEW)
        yield MapEntry("b", NULL)

    parent.encoded()._get_all_remote = AsyncMock(return_value=rows())
    assert {e.key: e.value async for e in await parent.get_all({"a", "b"})} == {"a": "new", "b": None}
    assert stats.size == 1 and (stats.hits, stats.misses) == (0, 4)
    await send(parent, data=UNKNOWN.data)
    parent.encoded()._get_remote = AsyncMock(return_value=UNKNOWN)
    with pytest.raises(pof.PofError):
        await parent.get("a")
    parent.encoded()._get_remote.assert_awaited_once()
    assert not stats.size


async def test_mutation_gap_and_late_reply(parent: Any) -> None:
    start = asyncio.Event()
    finish = asyncio.Event()

    async def delayed(key: str) -> PofFrame:
        start.set()
        await finish.wait()
        return OLD

    raw = parent.encoded()
    raw._get_remote = delayed
    pending = asyncio.create_task(parent.get("a"))
    await start.wait()
    await send(parent)
    finish.set()
    assert await pending == "old" and not parent.near_cache_stats.size
    raw._get_remote = AsyncMock(return_value=NEW)
    assert await parent.get("a") == "new"
    with Mutation(parent._near_cache, ["a"]):
        with Mutation(parent._near_cache, ["a"]):
            await send(parent)
        assert await parent.get("a") == "new"
        await send(parent)
    assert not parent.near_cache_stats.size
    assert await parent.get("a") == "new"
    parent._events_manager._ready.clear()
    parent._invalidate_near_cache()
    await send(parent)

    async def restore() -> None:
        parent._events_manager._ready.set()

    parent._session._wait_for_ready = restore
    assert await parent.get("a") == "new"
    assert not parent.near_cache_stats.size


async def test_shared_independent_reader_still_invalidates(parent: Any) -> None:
    parent._get_remote = AsyncMock(side_effect=["old", "peer"])
    async with await parent.near() as independent:
        assert await parent.get("a") == await independent.get("a") == "old"
        await send(parent)
        assert await parent.get("a") == "new"
        assert await independent.get("a") == "peer"
        assert parent._get_remote.await_count == 2
    assert parent._events_manager._has_full_listener()
