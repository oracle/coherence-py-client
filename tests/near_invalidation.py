# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent S3 Java writer and split-member invalidation checks."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, NearCacheOptions, Processors, Session
from coherence import _pof as pof
from coherence.event import MapListener


async def front(session: Session, name: str) -> Any:
    options = CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units=10))
    cache: Any = await session.get_cache(name, options)
    (group,) = cache._events_manager._filter_map.values()
    assert group.options[0] and cache._near_token() is not None
    return cache


async def java_writer(session: Session, storage: Any) -> None:
    name = f"pof-recovery-{uuid4().hex}"
    cache = await front(session, name)
    stats = cache.near_cache_stats
    number = pof.Int32 if session.format == "pof" else int
    seen: asyncio.Queue[str] = asyncio.Queue()
    listener = MapListener().on_any(lambda e: seen.put_nowait(e.description))
    await cache.add_map_listener(listener, lite=True)

    def java(command: str) -> str:
        return storage.request(f"recovery {name} {command}", "RECOVERY")

    async with asyncio.timeout(10):
        assert java("put k 12") == "old=null"
        assert await seen.get() == "insert"
        assert await cache.get("k") == await cache.get("k") == number(12)
        assert java("put k 17") == "old=12"
        assert await seen.get() == "update"
        assert stats.size == 0 and stats.invalidations == 1
        assert await cache.get("k") == number(17) and java("get k") == "17"
        java("remove k")
        assert await seen.get() == "delete"
        assert not await cache.contains_key("k") and stats.invalidations == 2
        assert await cache.get_or_default("k", "missing") == "missing"
        assert not stats.size and stats.hits == 1
    await cache.release()
    print(f"verified S3 writer on v{session._protocol_version} {session.format}")


async def near_invalidation(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await front(session, name)
    peer = await writer.get_cache(name)
    manager = cache._events_manager
    stats = cache.near_cache_stats
    events: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def observe(event: Any) -> None:
        events.put_nowait((event.key, event.description))

    listener = MapListener().on_any(observe)
    await cache.add_map_listener(listener, lite=True)
    async with asyncio.timeout(15):
        await peer.put("a", "first")
        assert await events.get() == ("a", "insert")
        held, release = asyncio.Event(), asyncio.Event()
        get = cache._get_remote

        async def delay(key: str, default: Any) -> Any:
            value = await get(key, default)
            held.set()
            await release.wait()
            return value

        async with asyncio.TaskGroup() as tasks:
            with patch.object(cache, "_get_remote", delay):
                old = tasks.create_task(cache.get("a"))
                await held.wait()
            await peer.put("a", "second")
            assert await events.get() == ("a", "update")
            assert await cache.get("a") == "second"
            release.set()
        assert old.result() == "first"
        assert await cache.get("a") == "second" and stats.hits == 1

        await peer.put("b", "temporary", ttl=500)
        assert await events.get() == ("b", "insert")
        assert {e.key: e.value async for e in await cache.get_all({"a", "b"})} == {"a": "second", "b": "temporary"}
        assert await events.get() == ("b", "delete")
        assert not await cache.contains_key("b") and stats.invalidations == 1
        # Deliver the real local UPDATE only after a second read has filled the front.
        deliver = manager._deliver
        pending: asyncio.Queue[Any] = asyncio.Queue()

        async def defer(message: Any) -> None:
            pending.put_nowait(message)

        with patch.object(manager, "_deliver", defer):
            assert await cache.put("a", "third") == "second"
            message = await pending.get()
            assert stats.size == 0 and stats.invalidations == 2
            assert await cache.get("a") == "third" and stats.size == 1
        await deliver(message)
        assert await events.get() == ("a", "update")
        assert stats.size == 0 and stats.invalidations == 3
        assert await cache.get("a") == "third"
        result = await cache.invoke_all(Processors.extract(), keys={"a"})
        assert [(e.key, e.value) async for e in result] == [("a", "third")]
        assert not stats.size
        assert await cache.get("a") == "third"
        await cache.remove_map_listener(listener)

        # A shared full listener must observe invalidation before its own reentrant read.
        read_back: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()

        async def on_update(event: Any) -> None:
            read_back.put_nowait((stats.size, await cache.get(event.key)))

        public = MapListener().on_updated(on_update)
        await cache.add_map_listener(public)
        await peer.put("a", "fourth")
        assert await read_back.get() == (0, "fourth")
        await cache.remove_map_listener(public)

    send = manager._send
    subscribed, accept = asyncio.Event(), asyncio.Event()

    async def hold(group: Any, subscribe: bool) -> None:
        await send(group, subscribe)
        subscribed.set()
        await accept.wait()

    with patch.object(manager, "_send", hold):
        for cycle in range(3):
            subscribed.clear()
            accept.clear()
            before = stats.bypasses
            async with asyncio.timeout(10):
                stream = cache._stream_handler._stream if session._protocol_version else manager._event_stream
                stream.cancel()
                await subscribed.wait()
                assert stats.size == stats.bytes == 0
                value = f"new-{cycle}"
                await peer.put("a", value)
                async with asyncio.TaskGroup() as tasks:
                    during = tasks.create_task(cache.get("a"))
                    await asyncio.sleep(0)
                    accept.set()
                await manager._wait_ready()
                assert during.result() == value and stats.bypasses == before + 1
                assert stats.size == 0
                hits = stats.hits
                assert await cache.get("a") == await cache.get("a") == value
                assert stats.hits == hits + 1
    await cache.release()
    assert stats.size == stats.bytes == 0
    print(f"verified invalidation on v{session._protocol_version} {session.format} to {service}")
