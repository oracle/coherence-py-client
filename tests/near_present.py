# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Present-key invalidation on real streams. No all-entry listener during these checks."""

import asyncio
from typing import Any, Callable
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, NearCacheOptions, PofFrame, Session, pof
from coherence.event import MapListener


async def _wait(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(6):
        while not predicate():
            await asyncio.sleep(0.01)


async def near_present(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    peer = await writer.get_cache(name)
    manager = cache._events_manager
    version = session._protocol_version
    portable = session.format == "pof"

    async def routes(count: int) -> None:
        await _wait(lambda: len(manager._key_map) == count and not manager._changes.locked())
        assert not manager._filter_map

    def frame(value: Any) -> PofFrame:
        return PofFrame(session._serializer.serialize(value))

    try:
        async with asyncio.timeout(30):
            await peer.put_all({"a": "one", "b": "two", "null": None})
            first = await cache.near(NearCacheOptions(mode="present", high_units=1))
            second = await cache.near(NearCacheOptions(mode="auto", high_units=4))
            raw = await cache.encoded().near(NearCacheOptions(mode="present", high_units=4)) if portable else None
            await routes(0)
            assert await first.get_or_default("missing", "absent") == "absent"
            await routes(0)
            assert await first.get("a") == await first.get("a") == "one"
            assert first.stats.hits == 1
            assert await second.get("a") == "one"
            if raw:
                assert await raw.get("a") == frame("one")
            await routes(1)
            (route,) = manager._key_map.values()
            assert route.options[0] and len(route.listeners) == (3 if raw else 2)
            await peer.put("unrelated", "other")
            await peer.put("a", "changed")
            await routes(0)
            assert first.stats.invalidations == second.stats.invalidations == 1
            if raw:
                assert raw.stats.invalidations == 1
                assert await raw.get("null") == await raw.get("null") == frame(None)
                assert raw.stats.hits == 1
                await raw.close()
            assert {e.key: e.value async for e in await second.get_all({"a", "b", "null", "missing"})} == {
                "a": "changed",
                "b": "two",
                "null": None,
            }
            await routes(2)
            await second.close()
            await routes(0)
            assert await first.get("a") == "changed"
            assert await first.get("b") == "two"
            await routes(1)
            assert next(iter(manager._key_map.values())).key_frame == session._serializer.serialize_key("b")
            await first.close()
            await routes(0)
            expiring = await cache.near(NearCacheOptions(mode="present", high_units=2, ttl=500))
            assert await expiring.get("a") == "changed"
            await routes(0)
            assert expiring.stats.num_expired == 1
            await expiring.close()

            left, right = (pof.Int32(1), pof.Int64(1)) if portable else (True, 1)
            await peer.put(left, "left")
            await peer.put(right, "right")
            reader = await cache.near(NearCacheOptions(mode="auto", high_units=4))
            assert await reader.get(left) == "left"
            assert await reader.get(right) == "right"
            await routes(2)
            await peer.remove(right)
            await routes(1)
            assert await reader.get(left) == "left"
            assert reader.stats.hits == 1

            updated = asyncio.Event()
            listener = MapListener().on_updated(lambda _: updated.set())
            await cache.add_map_listener(listener, left)
            await peer.put(left, "full")
            await updated.wait()
            assert await reader.get(left) == "full"
            await cache.remove_map_listener(listener, left)
            await routes(0)
            assert reader.stats.size == 0
            assert await reader.get(left) == "full"
            await cache.put(left, "local")
            assert await reader.get(left) == "local"

            # Real stream loss. A private key listener must not be needed for recovery.
            held, resume = asyncio.Event(), asyncio.Event()
            restore = manager._restore_transport

            async def pause() -> None:
                held.set()
                await resume.wait()
                await restore()

            with patch.object(manager, "_restore_transport", pause):
                stream = cache._stream_handler._stream if version else manager._event_stream
                stream.cancel()
                try:
                    await held.wait()
                    await routes(0)
                    assert reader.stats.size == 0
                    await peer.put(left, "gap")
                finally:
                    resume.set()
                await manager._wait_ready()
            assert await reader.get(left) == await reader.get(left) == "gap"
            await reader.close()
            await routes(0)
            await cache.release()
            options = CacheOptions(near_cache_options=NearCacheOptions(mode="present", high_units=4))
            cache = await session.get_cache(name, options)
            manager = cache._events_manager
            assert await cache.get("a") == await cache.get("a") == "changed"
            await routes(1)
            await peer.remove("a")
            await routes(0)
            assert await cache.get("a") is None
            await routes(0)
            print(f"verified present and auto on v{version} {session.format} to {service}")
    finally:
        await cache.release()
        await peer.release()
