# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Key-only subscriptions and scans against an independent writer."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewStatus, pof
from coherence.event import MapListener
from coherence.filter import InKeySetFilter, MapEventFilter


async def key_views(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-keys-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    frame = session._serializer.serialize_key
    manager = cache._events_manager
    original = cache._view_key_frames
    queries: list[bool] = []

    async def record(selector: Any) -> Any:
        queries.append(isinstance(selector, InKeySetFilter))
        return await original(selector)

    async def check(*keys: Any) -> None:
        expected = sorted(frame(k) for k in keys)
        assert sorted([frame(k) async for k in await peer.keys(filter=predicate)]) == expected
        async with asyncio.timeout(5):
            while True:
                await view.wait_ready()
                if not view.metrics.pending_keys and sorted(frame(k) for k in await view.snapshot()) == expected:
                    break
                await asyncio.sleep(0.01)
        assert await view.size() == len(keys)
        assert view.metrics.resident_bytes == sum(map(len, expected))
        assert all([await view.contains_key(k) for k in keys])

    try:
        await peer.put("a", number(11))
        await peer.put("b", number(5))
        with (
            patch.object(cache, "_view_key_frames", record),
            patch.object(cache, "entries", side_effect=AssertionError),
            patch.object(cache, "_view_entries", side_effect=AssertionError),
        ):
            async with asyncio.timeout(30), await cache.key_view(predicate) as view:
                assert [(g.target.mask, g.options[0]) for g in manager._filter_map.values()] == [
                    (0x14, True),
                    (0x09, True),
                ]
                await check("a")
                assert queries == [False]
                await peer.put("a", number(12))  # remained within the predicate
                await peer.put("b", number(13))
                await check("a", "b")
                assert queries == [False, True]
                await peer.put("a", number(8))
                await check("b")
                assert not await view.contains_key("a")
                # The same enter route may carry full values for another subscriber.
                events: asyncio.Queue[Any] = asyncio.Queue()
                listener = MapListener().on_any(events.put_nowait)
                enters = MapEventFilter(0x09, predicate)
                await cache.add_map_listener(listener, enters)
                await peer.put("c", number(15))
                assert (await events.get()).new == number(15)
                await check("b", "c")
                assert view.metrics.resync_count == 0 and all(queries[1:])
                await cache.remove_map_listener(listener, enters)
                await view.wait_ready()
                assert view.metrics.resync_count == 1 and not queries[-1]
                await peer.remove("b")
                await check("c")
                assert queries[-1]
                manager._disconnect()
                assert view.status == ViewStatus.RECOVERING
                await peer.put("missed", number(42))
                await peer.remove("c")
                await manager._reconnect()
                await check("missed")
                assert view.metrics.resync_count == 2 and not queries[-1]
                await peer.truncate()
                await check()
                await peer.put("short", number(20), ttl=1000)
                await check("short")
                async with asyncio.timeout(5):
                    while await peer.contains_key("short"):
                        await asyncio.sleep(0.02)
                await check()
            assert view.status == ViewStatus.CLOSED and not manager._filter_map
            if session.format == "pof":
                await peer.put(pof.Int32(1), number(11))
                await peer.put(pof.Int64(1), number(12))
                async with await cache.key_view(predicate) as view:
                    await check(pof.Int32(1), pof.Int64(1))
                    await peer.remove(pof.Int32(1))
                    await check(pof.Int64(1))
                    assert queries[-1]
    finally:
        await cache.release()
        await peer.release()
    print(f"verified key view on v{session._protocol_version} {session.format} to {service}")
