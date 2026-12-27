# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify the v1 JSON near cache with a separate writer on split storage and proxy members."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, NearCacheOptions, Session
from coherence.event import MapLifecycleEvent, MapListener


async def near_lifecycle(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    options = CacheOptions(near_cache_options=NearCacheOptions(high_units=10))
    cache: Any = await session.get_cache(name, options)
    peer = await writer.get_cache(name)
    stats = cache.near_cache_stats
    manager = cache._events_manager
    await peer.put("a", "initial")
    assert await cache.get("a") == "initial"
    assert stats.size == 1 and stats.bytes > 0

    # A public listener sharing the near-cache subscription should see the refreshed row.
    updates: asyncio.Queue[str] = asyncio.Queue()

    async def observe(event: Any) -> None:
        updates.put_nowait(await cache.get(event.key))

    listener = MapListener().on_updated(observe)
    await cache.add_map_listener(listener)
    await peer.put("a", "updated")
    assert await asyncio.wait_for(updates.get(), 5) == "updated"
    assert stats.hits == 1 and stats.misses == 1
    await cache.remove_map_listener(listener)

    # The front must already be empty at the first public lifecycle callback.
    notices: asyncio.Queue[tuple[str, int, int]] = asyncio.Queue()

    def notice(cache_name: str) -> None:
        notices.put_nowait((cache_name, stats.size, stats.bytes))

    cache.on(MapLifecycleEvent.TRUNCATED, notice)
    cache.on(MapLifecycleEvent.DESTROYED, notice)
    await peer.truncate()
    assert await asyncio.wait_for(notices.get(), 5) == (name, 0, 0)
    assert not await cache.contains_key("a")
    assert await cache.get_or_default("a", "absent") == "absent"
    await peer.put("a", "again")
    assert await cache.get("a") == "again"

    # Stop the stream before resubscription. Hold the real subscribe completion
    # independently of the channel so the reads start with uncertain coverage.
    restoring, resume = asyncio.Event(), asyncio.Event()
    subscribed, accept = asyncio.Event(), asyncio.Event()
    restore, send = manager._restore_transport, manager._send

    async def hold_restore() -> None:
        restoring.set()
        await resume.wait()
        await restore()

    async def hold_ack(group: Any, subscribe: bool) -> None:
        await send(group, subscribe)
        subscribed.set()
        await accept.wait()

    async def bulk() -> dict[str, str]:
        return {e.key: e.value async for e in await cache.get_all({"a", "b"})}

    with patch.object(manager, "_restore_transport", hold_restore), patch.object(manager, "_send", hold_ack):
        for cycle in range(3):
            for barrier in (restoring, resume, subscribed, accept):
                barrier.clear()
            current = f"cycle-{cycle}"
            before = stats.gets, stats.puts
            async with asyncio.timeout(10):
                cache._stream_handler._stream.cancel()
                await restoring.wait()
                assert stats.size == stats.bytes == 0
                await peer.put_all({"a": current, "b": current})
                resume.set()
                await subscribed.wait()
                async with asyncio.TaskGroup() as group:
                    single = group.create_task(cache.get("a"))
                    default = group.create_task(cache.get_or_default("a", "absent"))
                    contains = group.create_task(cache.contains_key("a"))
                    many = group.create_task(bulk())
                    await asyncio.sleep(0)
                    assert not any(task.done() for task in (single, default, contains, many))
                    accept.set()
                assert single.result() == default.result() == current
                assert contains.result()
                assert many.result() == {"a": current, "b": current}
                assert (stats.gets, stats.puts) == before
                assert stats.size == stats.bytes == 0
                assert await cache.get("a") == await cache.get("a") == current
                assert stats.size == 1 and stats.puts == before[1] + 1

    await peer.destroy()
    assert await asyncio.wait_for(notices.get(), 5) == (name, 0, 0)
    assert cache.destroyed
    assert not manager._gap_handlers
    replacement = await session.get_cache(name, options)
    assert replacement is not cache and await replacement.get("a") is None
    await replacement.put("a", "new")
    assert await replacement.get("a") == "new"
    await replacement.release()
    assert replacement.near_cache_stats.size == replacement.near_cache_stats.bytes == 0
    assert not replacement._events_manager._gap_handlers
    print(f"verified near-cache lifecycle on v1 JSON to {service} with three stream gaps")
