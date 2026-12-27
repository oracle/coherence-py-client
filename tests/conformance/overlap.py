# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.


"""Overlapping views, a shared public listener and an optional invalidating front."""

import asyncio
import json
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, Extractors, Filters, NearCacheOptions, Session, _pof
from coherence._repair import ViewCapacityError
from coherence.event import MapListener


async def overlap(session: Session, writer: Session, service: str, near: bool, core: str) -> None:
    name = f"{service}-s4-{uuid4().hex}"
    options = (
        CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units_memory=128)) if near else None
    )
    cache: Any = await session.get_cache(name, options)
    peer = await writer.get_cache(name)
    manager = cache._events_manager
    initial = set(manager._gap_handlers)
    stats = cache.near_cache_stats
    number = _pof.Int32 if session.format == "pof" else int
    seen: asyncio.Queue[str] = asyncio.Queue()
    listener = MapListener().on_any(lambda event: seen.put_nowait(event.key))
    views: list[Any] = []
    predicates = [Filters.greater(Extractors.identity(), number(limit)) for limit in (10, 20, 10)]
    volume = 0

    async def change(key: str, value: int) -> None:
        nonlocal volume
        await peer.put(key, number(value))
        assert await asyncio.wait_for(seen.get(), 5) == key
        volume += 1

    async def compare() -> None:
        for view, predicate in zip(views, predicates, strict=True):
            expected = {e.key: e.value async for e in await peer.entries(filter=predicate)}
            async with asyncio.timeout(6):
                await view.wait_ready()
                while view.metrics.pending_keys or {e.key: e.value for e in await view.snapshot()} != expected:
                    await asyncio.sleep(0.01)
            assert view.metrics.resident_entries == len(expected) and view.metrics.resident_bytes <= 1024

    try:
        await cache.add_map_listener(listener)
        for condition in predicates:
            views.append(
                await cache.view(condition, max_entries=10, max_bytes=1024, max_dirty_keys=8, max_pending_bytes=512)
            )
        await change("k", 12)
        await compare()
        with patch.object(cache, "_get_remote", wraps=cache._get_remote) as remote:
            for _ in range(100):
                assert await cache.get("k") == number(12)
            rpc = remote.await_count
            assert rpc == (1 if near else 100)
        if near:
            assert stats.hits == 99 and stats.misses == 1 and 0 < stats.bytes <= 128
        await change("b", 22)
        await compare()
        # Reject an incomplete result while the existing views keep serving reads.
        for limit in ({"max_entries": 1}, {"max_bytes": 1}):
            try:
                await cache.view(predicates[0], **limit)
            except ViewCapacityError:
                pass
            else:
                raise AssertionError("Incomplete view escaped its budget")
        assert len(manager._gap_handlers) == len(initial) + 3
        await views.pop().close()
        predicates.pop()
        await change("k", 31)
        assert await cache.get("k") == number(31)
        await compare()
        manager._disconnect()
        assert all(not v.ready and not v.metrics.resident_bytes for v in views)
        if near:
            assert stats.bytes == 0
        await peer.put("k", number(15))
        await peer.remove("b")
        await manager._reconnect()
        await compare()
        assert all(v.metrics.resync_count == 1 for v in views)
        assert await cache.get("k") == number(15) and await cache.get("b") is None
        await change("k", 0)
        await compare()
        # Exercise the byte bound, including a key too large to admit.
        oversized = "x" * 150
        await change(oversized, 3)
        assert await cache.get(oversized) == number(3)
        if near:
            assert stats.bytes <= 128 and not await cache._near_cache.contains_key(oversized)
        await compare()
        assert seen.empty()
    finally:
        for view in views:
            await view.close()
        await cache.remove_map_listener(listener)
        assert manager._gap_handlers == initial
        await cache.release()
        await peer.release()
    assert not manager._filter_map and not manager._gap_handlers
    if near:
        assert stats.size == stats.bytes == 0
    print(
        json.dumps(
            dict(
                s4="overlap",
                ce=core,
                cache=name,
                protocol=f"v{session._protocol_version}",
                format=session.format,
                storage=service,
                near=near,
                publicEvents=volume,
                hotReads=100,
                remoteGets=rpc,
            )
        ),
        flush=True,
    )
