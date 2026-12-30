# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Cold-fill and key listener races, with explicit subscription barriers."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from coherence import CacheOptions, NearCacheOptions, PofFrame
from coherence._near import Mutation
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.entry import MapEntry
from coherence.event import MapListener
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_near_invalidation import session

pytestmark = pytest.mark.asyncio


def options() -> NearCacheOptions:
    return NearCacheOptions(mode="present", high_units=3)


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def source(request: Any) -> AsyncIterator[Any]:
    cache = request.param("present", session(), JSONSerializer())
    manager = cache._events_manager
    manager._send = AsyncMock()
    await cache._post_create()
    try:
        yield cache
    finally:
        await cache.release()
        assert not manager._key_map
        assert not manager._filter_map


async def changed(source: Any, key: Any) -> None:
    await source._events_manager._deliver(
        MapEventMessage(id=2, key=source._serializer.serialize_key(key), newValue=b"unreadable")
    )


async def test_ack_before_single_and_shared_lifetime(source: Any) -> None:
    manager = source._events_manager
    entered, ack = asyncio.Event(), asyncio.Event()

    async def send(group: Any, add: bool) -> None:
        assert group.key_frame == b'\x15"a"'
        assert group.options[0]
        if add:
            entered.set()
            await ack.wait()

    manager._send.side_effect = send
    source._get_remote = AsyncMock(return_value="one")
    one = await source.near(options())
    two = await source.near(NearCacheOptions(mode="auto", high_units=2))
    manager._send.assert_not_called()
    reads = asyncio.gather(one.get("a"), one.get("a"), two.get("a"))
    await asyncio.wait_for(entered.wait(), 3)
    source._get_remote.assert_not_called()
    ack.set()
    assert await reads == ["one"] * 3
    source._get_remote.assert_awaited()
    assert source._get_remote.await_count == 2
    manager._send.assert_awaited_once()
    await one.close()
    manager._send.assert_awaited_once()
    assert await two.get("a") == "one"
    await two.close()
    assert manager._send.await_count == 2
    assert not manager._key_map


@pytest.mark.parametrize("action", ["event", "mutation", "deny", "close", "cancel"])
async def test_interrupt_subscription(source: Any, action: str) -> None:
    manager = source._events_manager
    entered, ack = asyncio.Event(), asyncio.Event()

    async def send(group: Any, add: bool) -> None:
        if add:
            entered.set()
            await ack.wait()
            if action == "deny":
                raise ValueError("denied")

    manager._send.side_effect = send
    source._get_remote = AsyncMock(return_value="old")
    reader = await source.near(options())
    pending = asyncio.create_task(reader.get("key"))
    await asyncio.wait_for(entered.wait(), 3)
    if action == "event":
        await changed(source, "key")
    elif action == "mutation":
        with Mutation(reader._front, ["key"]):
            pass
    elif action == "close":
        await reader.close()
    elif action == "cancel":
        pending.cancel()
    ack.set()
    if action in ("deny", "close", "cancel"):
        failure = {"deny": ValueError, "close": RuntimeError, "cancel": asyncio.CancelledError}[action]
        with pytest.raises(failure):
            await pending
        source._get_remote.assert_not_called()
    else:
        assert await pending == "old"
    await reader._front.drain_present()
    assert not manager._key_map
    assert not reader._front._fills
    assert not reader.stats.size
    await reader.close()


async def test_bulk_partial_and_stale_row(source: Any) -> None:
    manager = source._events_manager
    sent, resume = asyncio.Event(), asyncio.Event()

    async def rows() -> AsyncIterator[MapEntry[str, int]]:
        assert len(manager._key_map) == 3
        yield MapEntry("a", 1)
        sent.set()
        await resume.wait()
        yield MapEntry("b", 2)

    source._get_all_remote = AsyncMock(side_effect=lambda _: rows())
    async with await source.near(options()) as reader:
        pending = asyncio.create_task(reader.get_all({"a", "b", "missing"}))
        await asyncio.wait_for(sent.wait(), 3)
        await changed(source, "a")
        resume.set()
        assert {row.key: row.value async for row in await pending} == {"a": 1, "b": 2}
        await reader._front.drain_present()
        assert set(manager._key_map) == {b'\x15"b"'}
        assert reader.stats.size == 1
    assert not manager._key_map


async def test_full_to_lite_change_and_reacquire(source: Any) -> None:
    manager = source._events_manager
    source._get_remote = AsyncMock(side_effect=["one", "two", "three"])
    public = MapListener()
    async with await source.near(options()) as reader:
        assert await reader.get("a") == "one"
        await source.add_map_listener(public, "a")
        held, resume = asyncio.Event(), asyncio.Event()

        async def change(group: Any, add: bool) -> None:
            if add:
                held.set()
                await resume.wait()

        manager._send.side_effect = change
        removal = asyncio.create_task(source.remove_map_listener(public, "a"))
        await asyncio.wait_for(held.wait(), 3)
        assert reader.stats.size == 0
        assert await reader.get("a") == "two"
        assert reader.stats.bypasses == 1
        resume.set()
        await removal
        assert await reader.get("a") == "three"
        assert await reader.get("a") == "three"
    assert not manager._key_map


async def test_miss_reacquire_during_unsubscribe(source: Any) -> None:
    manager = source._events_manager
    held, resume = asyncio.Event(), asyncio.Event()

    async def change(group: Any, add: bool) -> None:
        if not add:
            held.set()
            await resume.wait()

    manager._send.side_effect = change
    source._get_remote = AsyncMock(side_effect=[None, "new"])
    async with await source.near(options()) as reader:
        assert await reader.get("a") is None
        await asyncio.wait_for(held.wait(), 3)
        next_read = asyncio.create_task(reader.get("a"))
        await asyncio.sleep(0)
        source._get_remote.assert_awaited_once()
        resume.set()
        assert await next_read == "new"
        assert manager._send.await_count == 3
    assert not manager._key_map


async def test_attached_present_and_encoded_readers(source: Any) -> None:
    cache = type(source)("raw", session(), PofSerializer(), CacheOptions(near_cache_options=options()))
    manager = cache._events_manager
    manager._send = AsyncMock()
    await cache._post_create()
    cache._get_remote = AsyncMock(return_value="one")
    encoded = cache.encoded()
    unknown = PofFrame(bytes.fromhex("15939c010040"))
    encoded._get_remote = AsyncMock(return_value=unknown)
    try:
        assert await cache.get("a") == "one"
        async with await encoded.near(options()) as reader:
            assert await reader.get("a") == unknown
            manager._send.assert_awaited_once()
            await changed(cache, "a")
            assert reader.stats.size == 0
            assert cache.near_cache_stats.size == 0
        await cache._near_cache.drain_present()
        assert not manager._key_map
    finally:
        await cache.release()


async def test_denied_bulk_subscription_releases_earlier_keys(source: Any) -> None:
    manager = source._events_manager
    adds = 0

    async def change(group: Any, add: bool) -> None:
        nonlocal adds
        if add:
            adds += 1
            if adds == 2:
                raise ValueError("denied")

    manager._send.side_effect = change
    source._get_remote = AsyncMock(return_value=0)
    source._get_all_remote = AsyncMock()
    async with await source.near(options()) as reader:
        with pytest.raises(ValueError, match="denied"):
            await reader.get_all({"a", "b", "c"})
        source._get_all_remote.assert_not_called()
        await reader._front.drain_present()
        assert not manager._key_map and not reader._front._fills
        assert not reader.stats.size
        assert await reader.get("a") == 0
        assert reader.stats.size == 1


async def test_attached_auto_encoded_front(source: Any) -> None:
    opts = NearCacheOptions(mode="auto", high_units=1, encoded=True)
    cache = type(source)("framed", session(), PofSerializer(), CacheOptions(near_cache_options=opts))
    manager = cache._events_manager
    manager._send = AsyncMock()
    await cache._post_create()
    raw = cache.encoded()
    null = PofFrame(bytes.fromhex("1564"))
    raw._get_remote = AsyncMock(return_value=null)
    try:
        assert await raw.get("a") == null
        assert await raw.get("a") == null
        raw._get_remote.assert_awaited_once()
        manager._send.assert_awaited_once()
        assert cache.near_cache_stats.hits == 1
        await changed(cache, "a")
        assert not cache.near_cache_stats.size
        await cache._near_cache.drain_present()
        assert not manager._key_map
    finally:
        await cache.release()


async def test_unrouteable_key_withdraws_present_entries(source: Any) -> None:
    source._get_remote = AsyncMock(side_effect=[1, 2, 3])
    manager = source._events_manager
    async with await source.near(options()) as reader:
        assert await reader.get("a") == 1
        assert await reader.get("b") == 2
        await manager._deliver(MapEventMessage(id=2, key=b"invalid"))
        await reader._front.drain_present()
        assert not reader.stats.size and not manager._key_map
        assert await reader.get("b") == 3
