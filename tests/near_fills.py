# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Hold real read results until the near cache has observed a peer's mutations."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, NearCacheOptions, Session
from coherence.event import MapEventType, MapListener


async def near_fills(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name, CacheOptions(near_cache_options=NearCacheOptions(high_units=20)))
    peer = await writer.get_cache(name)
    near = cache._near_cache
    observed: asyncio.Queue[tuple[str, MapEventType]] = asyncio.Queue()

    async def observe(event: Any) -> None:
        observed.put_nowait((event.key, event.type))

    listener = MapListener().on_any(observe)
    await cache.add_map_listener(listener)

    async def next_event(key: str, kind: MapEventType) -> None:
        assert await asyncio.wait_for(observed.get(), 5) == (key, kind)

    held, resume = asyncio.Event(), asyncio.Event()
    read = near.read

    async def delayed(key: str, current: Any, fetch: Any, *, missing: Any = None) -> Any:
        async def hold() -> Any:
            value = await fetch()
            held.set()
            await resume.wait()
            return value

        return await read(key, current, hold, missing=missing)

    await peer.put("other", 12)
    await next_event("other", MapEventType.ENTRY_INSERTED)
    for key in ("update", "delete", "expire"):
        held.clear()
        resume.clear()
        await peer.put(key, 10, ttl=500 if key == "expire" else 0)
        await next_event(key, MapEventType.ENTRY_INSERTED)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            with patch.object(near, "read", delayed):
                old = tasks.create_task(cache.get_or_default(key, 99))
                await held.wait()
            assert await cache.get("other") == 12
            if key == "delete":
                await peer.remove(key)
            if key != "update":
                await next_event(key, MapEventType.ENTRY_DELETED)
                assert await cache.get_or_default(key, 99) == 99
            await peer.put(key, 11)
            await next_event(key, MapEventType.ENTRY_UPDATED if key == "update" else MapEventType.ENTRY_INSERTED)
            assert await cache.get(key) == 11
            resume.set()
        assert old.result() == 10
        hits = near.stats.hits
        assert await cache.get(key) == 11 and near.stats.hits == hits + 1

    for k in ("a", "b"):
        await peer.put(k, 20)
        await next_event(k, MapEventType.ENTRY_INSERTED)
    held.clear()
    resume.clear()
    read_all = near.read_all

    async def delayed_bulk(keys: Any, current: Any, fetch: Any) -> Any:
        async def collect(missing: Any) -> AsyncIterator[Any]:
            async for row in await fetch(missing):
                yield row
            held.set()
            await resume.wait()

        async def start(missing: Any) -> AsyncIterator[Any]:
            return collect(missing)

        return await read_all(keys, current, start)

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        with patch.object(near, "read_all", delayed_bulk):
            bulk = tasks.create_task(cache.get_all({"other", "a", "b", "c"}))
            await held.wait()
        assert near.stats.size == 4
        await peer.remove("a")
        await next_event("a", MapEventType.ENTRY_DELETED)
        for k in ("a", "c"):
            await peer.put(k, 21)
            await next_event(k, MapEventType.ENTRY_INSERTED)
        resume.set()
    assert {e.key: e.value async for e in bulk.result()} == {"other": 12, "a": 20, "b": 20}
    hits = near.stats.hits
    assert near.stats.size == 5
    assert await cache.get("b") == 20 and near.stats.hits == hits + 1
    assert await cache.get("a") == await cache.get("c") == 21 and near.stats.hits == hits + 1
    await cache.remove_map_listener(listener)
    await cache.release()
    print(f"verified near-cache fills on v1 JSON to {service}")
