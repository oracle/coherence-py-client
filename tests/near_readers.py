# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent readers share event coverage, never resident state or lifetime."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, NearCacheOptions, PofFrame, Session
from coherence.event import MapLifecycleEvent, MapListener


async def near_readers(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    peer = await writer.get_cache(name)
    manager = cache._events_manager
    updates: asyncio.Queue[str] = asyncio.Queue()
    listener: MapListener[Any, Any] = MapListener().on_updated(lambda event: updates.put_nowait(event.key))
    truncated, destroyed = asyncio.Event(), asyncio.Event()
    cache.on(MapLifecycleEvent.TRUNCATED, lambda _: truncated.set())
    cache.on(MapLifecycleEvent.DESTROYED, lambda _: destroyed.set())

    async with asyncio.timeout(30):
        await peer.put("a", "one")
        await peer.put("b", None)
        await cache.add_map_listener(listener, lite=True)
        first = await cache.near(NearCacheOptions(mode="invalidate", high_units=1))
        second = await cache.near()
        raw = await cache.encoded().near() if session.format == "pof" else None
        readers = [first, second] if raw is None else [first, second, raw]
        assert cache.near_cache_stats is None and len(manager._filter_map) == 1
        assert await first.get("a") == await first.get("a") == "one"
        assert first.stats.hits == 1 and second.stats.size == 0
        assert {e.key: e.value async for e in await second.get_all({"a", "b", "missing"})} == {"a": "one", "b": None}
        assert await second.get_or_default("b", "missing") is None
        assert await second.get_or_default("missing", "default") == "default"
        assert second.stats.size == 1
        if raw:
            frames = {e.key: e.value async for e in await raw.get_all({"a", "b", "missing"})}
            assert frames == {"a": PofFrame(session._serializer.serialize("one")), "b": PofFrame(bytes.fromhex("1564"))}
            assert raw.stats.size == 2 and await raw.get("b") == frames["b"] and raw.stats.hits == 1
        await peer.put("a", "two")
        assert await updates.get() == "a"
        assert all(reader.stats.invalidations == 1 for reader in readers)
        for reader in (first, second):
            assert await reader.get("a") == "two"
        await cache.put("a", "local")
        assert first.stats.size == second.stats.size == 0
        assert await updates.get() == "a"
        assert await second.get("a") == "local"
        if raw:
            assert await raw.get("a") == PofFrame(session._serializer.serialize("local"))
            await cache.encoded().put("a", PofFrame(session._serializer.serialize("framed")))
            assert await updates.get() == "a"
            assert await second.get("a") == "framed"
            assert await raw.get("a") == PofFrame(session._serializer.serialize("framed"))
        # Hold restoration with no listener transport. Close just one registration
        # during the gap. The peer write must be visible to both surviving APIs.
        held, resume = asyncio.Event(), asyncio.Event()
        restore = manager._restore_transport

        async def pause() -> None:
            held.set()
            await resume.wait()
            await restore()

        with patch.object(manager, "_restore_transport", pause):
            stream = cache._stream_handler._stream if session._protocol_version else manager._event_stream
            stream.cancel()
            await held.wait()
            assert all(reader.stats.size == reader.stats.bytes == 0 for reader in readers)
            await first.close()
            await peer.put("a", "gap")
            resume.set()
            await manager._wait_ready()
        assert first.closed and not second.closed
        assert await second.get("a") == await second.get("a") == "gap"
        if raw:
            assert await raw.get("a") == PofFrame(session._serializer.serialize("gap"))
        await peer.put("a", "restored")
        assert await updates.get() == "a"
        assert await second.get("a") == "restored"
        if raw:
            assert raw.stats.size == 0
            await raw.close()
        await peer.truncate()
        await truncated.wait()
        assert second.stats.size == 0 and await second.get("a") is None
        await peer.put("a", "before destroy")
        assert await second.get("a") == "before destroy"
        await peer.destroy()
        await destroyed.wait()
        assert cache.destroyed and second.closed and second.stats.size == 0
        assert not manager._gap_handlers and not manager._filter_map
        replacement = await session.get_cache(name)
        assert replacement is not cache
        fresh = await replacement.near()
        assert fresh.stats.size == 0 and await fresh.get("a") is None
        await replacement.put("a", "new")
        assert await fresh.get("a") == "new"
        async with await replacement.view(Filters.equals(Extractors.identity(), "new")) as view:
            async with await replacement.near() as temporary:
                assert await temporary.get("a") == "new"
            assert temporary.closed and await view.get("a") == "new"
        assert await fresh.get("a") == "new"
        await second.close()
        await replacement.release()
        assert fresh.closed and fresh.stats.bytes == 0
    print(f"verified near readers on v{session._protocol_version} {session.format} to {service}")


async def listener_free(session: Session, writer: Session, service: str) -> None:
    """Retain lifecycle coverage without key or all-entry registrations."""
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    peer = await writer.get_cache(name)
    manager = cache._events_manager
    truncated, destroyed = asyncio.Event(), asyncio.Event()
    cache.on(MapLifecycleEvent.TRUNCATED, lambda _: truncated.set())
    cache.on(MapLifecycleEvent.DESTROYED, lambda _: destroyed.set())

    def frame(s: str) -> PofFrame:
        return PofFrame(session._serializer.serialize(s))

    async with asyncio.timeout(30):
        await peer.put("key", "initial")
        await peer.put("null", None)
        options = NearCacheOptions(mode="none", ttl=30000, high_units_memory=1024)
        reader = await cache.near(options)
        raw = await cache.encoded().near(options) if session.format == "pof" else None
        assert {e.key: e.value async for e in await reader.get_all({"key", "null", "absent"})} == {
            "key": "initial",
            "null": None,
        }
        assert reader.stats.size == 1
        if raw:
            assert await raw.get("key") == frame("initial")
            assert await raw.get("null") == PofFrame(bytes.fromhex("1564"))
        assert not manager._filter_map and not manager._key_map
        await peer.put("key", "remote")
        assert await cache.get("key") == "remote"
        assert await reader.get("key") == "initial"
        if raw:
            assert await raw.get("key") == frame("initial")
            await cache.encoded().put("key", frame("local"))
            assert await raw.get("key") == frame("local")
        else:
            await cache.put("key", "local")
        assert await reader.get("key") == "local"
        await cache.remove("key")
        assert await reader.get("key") is None
        if raw:
            assert await raw.get("key") is None
        await peer.put("key", "before")
        short = NearCacheOptions(mode="none", ttl=256, high_units=1)
        async with await cache.near(short) as bounded:
            frames = await cache.encoded().near(short) if raw else None
            assert await bounded.get("key") == "before"
            if frames:
                assert await frames.get("key") == frame("before")
            await peer.put("key", "after")
            await asyncio.sleep(0.26)
            # A slow first response can already miss the admission window.
            assert await bounded.get("key") == "after" and bounded.stats.hits == 0
            if frames:
                assert await frames.get("key") == frame("after") and frames.stats.hits == 0
                await frames.close()
        assert await reader.get("key") == "after"
        if raw:
            assert await raw.get("key") == frame("after")
        # Lose the lifecycle stream with no subscriptions on the handle.
        assert not manager._filter_map and not manager._key_map
        held, resume = asyncio.Event(), asyncio.Event()
        restore = manager._restore_transport

        async def pause() -> None:
            held.set()
            await resume.wait()
            await restore()

        with patch.object(manager, "_restore_transport", pause):
            stream = cache._stream_handler._stream if session._protocol_version else manager._event_stream
            stream.cancel()
            await held.wait()
            assert reader.stats.size == 0 and (not raw or raw.stats.size == 0)
            await peer.put("key", "during")
            resume.set()
            await manager._wait_ready()
        assert await reader.get("key") == "during"
        if raw:
            assert await raw.get("key") == frame("during")
        await peer.truncate()
        await truncated.wait()
        assert reader.stats.bytes == 0 and (not raw or raw.stats.bytes == 0)
        await peer.put("key", "reborn")
        assert await reader.get("key") == "reborn"
        assert not manager._filter_map and not manager._key_map
        await peer.destroy()
        await destroyed.wait()
        assert reader.closed and (not raw or raw.closed)
        assert reader.stats.size == 0
        print(f"verified listener-free on v{session._protocol_version} {session.format} to {service}")
        if raw:
            print(f"verified listener-free on v{session._protocol_version} encoded to {service}")
