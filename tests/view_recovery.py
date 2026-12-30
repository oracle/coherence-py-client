# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Hold real cache streams across gaps while a second session writes to split S2 members."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, Extractors, Filters, NearCacheOptions, Session, ViewStatus, _pof
from coherence.event import MapListener
from tests.unit.pof_manifest import load_manifest


async def view_recovery(session: Session, writer: Session, service: str, near: bool = False) -> None:
    name = f"{service}-{uuid4().hex}"
    options = CacheOptions(near_cache_options=NearCacheOptions(high_units=100)) if near else None
    cache: Any = await session.get_cache(name, options)
    peer = await writer.get_cache(name)
    number = _pof.Int32 if session.format == "pof" else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    observed: asyncio.Queue[str] = asyncio.Queue()
    public = MapListener().on_any(lambda e: observed.put_nowait(e.key))
    await cache.add_map_listener(public)
    view = await cache.view(predicate)
    manager = cache._events_manager

    async def check() -> None:
        reference = {e.key: e.value async for e in await peer.entries(filter=predicate)}
        async with asyncio.timeout(6):
            while True:
                await view.wait_ready()
                actual = {e.key: e.value for e in await view.snapshot()}
                if not view.metrics.pending_keys and actual == reference:
                    return
                await asyncio.sleep(0.01)

    async def write(key: str, value: int | None) -> None:
        if value is None:
            await peer.remove(key)
        else:
            await peer.put(key, number(value))
        assert await asyncio.wait_for(observed.get(), 5) == key
        await check()

    cases = load_manifest()["view"]["events"]
    assert len(cases) == 8
    for index, case in enumerate(cases):
        key = str(index)
        if case["old"] is not None:
            await write(key, case["old"])
        await write(key, case["new"])
        assert await view.contains_key(key) == (case["action"] == "upsert")
    await write("a", 12)
    if near:
        assert await cache.get("a") == 12
        hits = cache.near_cache_stats.hits
        assert await cache.get("a") == 12 and cache.near_cache_stats.hits == hits + 1
    assert view.metrics.resync_count == 0

    # Drop one full upsert before dispatch on each stream. Keep the channel connected.
    deliver = manager._deliver
    restore = manager._restore_transport
    held = asyncio.Event()
    resume = asyncio.Event()
    dropping = False

    async def interrupt(message: Any) -> None:
        nonlocal dropping
        if dropping:
            dropping = False
            assert message.key == session._serializer.serialize_key("a")
            stream = cache._stream_handler._stream if session._protocol_version else manager._event_stream
            stream.cancel()
            return
        await deliver(message)

    async def restore_after_write() -> None:
        held.set()
        await resume.wait()
        await restore()

    with patch.object(manager, "_deliver", interrupt), patch.object(manager, "_restore_transport", restore_after_write):
        for attempt in range(1, 4):
            held.clear()
            resume.clear()
            dropping = True
            await peer.put("a", number(12 + attempt))
            await asyncio.wait_for(held.wait(), 5)
            assert view.status == ViewStatus.RECOVERING
            assert not view.metrics.resident_entries
            try:
                await view.get("a")
            except ConnectionError:
                pass
            else:
                raise AssertionError("Read succeeded during a known gap")
            await peer.put("missed", number(20 + attempt))
            resume.set()
            await asyncio.wait_for(view.wait_ready(), 6)
            assert view.metrics.resync_count == attempt
            assert await view.get("a") == number(12 + attempt)
            assert await view.get("missed") == number(20 + attempt)
            await check()

    # A full snapshot alone does not prove the restored lite route works (Java #231).
    await write("a", 0)
    await write("a", 47)
    await peer.clear()
    await check()
    assert await view.size() == 0
    await peer.put("a", number(31))
    await check()
    await peer.remove("a")
    await check()
    await peer.put("expiring", number(22), ttl=500)
    async with asyncio.timeout(6):
        while not await view.contains_key("expiring"):
            await asyncio.sleep(0.01)
        while await view.contains_key("expiring"):
            await asyncio.sleep(0.01)
    await check()
    await peer.put("before", number(32))
    await check()
    await peer.truncate()
    await peer.put("after", number(33))
    async with asyncio.timeout(6):
        while view.metrics.resync_count < 4:
            await asyncio.sleep(0.01)
    await check()
    assert view.metrics.resync_count == 4
    assert await view.get("after") == number(33)
    assert not await view.contains_key("before")
    await peer.destroy()
    async with asyncio.timeout(6):
        while view.status != ViewStatus.CLOSED:
            await asyncio.sleep(0.01)
    await view.close()
    assert not manager._gap_handlers
    replacement = await session.get_cache(name, options)
    fresh = await replacement.view(predicate)
    assert await fresh.size() == 0
    await replacement.release()
    assert fresh.status == ViewStatus.CLOSED
    await fresh.close()
    print(f"verified CQC recovery on v{session._protocol_version} {session.format} to {service}, near={near}")


async def periodic_and_session_close(session: Session, writer: Session) -> None:
    """Suppress an event without a stream error. Only the periodic reload can see this write."""
    name = f"pof-{uuid4().hex}"
    cache = await session.get_cache(name)
    peer = await writer.get_cache(name)
    await peer.put("silent", "original")
    view = await cache.view(Filters.always(), verify_interval_seconds=0.25)
    assert await view.get("silent") == "original"
    ignored = asyncio.Event()

    async def ignore(update: Any) -> None:
        ignored.set()

    with patch.object(cache._events_manager, "_deliver", ignore):
        await peer.put("silent", "replacement")
        await asyncio.wait_for(ignored.wait(), 5)
    async with asyncio.timeout(6):
        while not view.metrics.resync_count or not view.ready or await view.get("silent") != "replacement":
            await asyncio.sleep(0.01)
    assert view.metrics.last_error is None
    await session.close()
    assert view.status == ViewStatus.CLOSED
    await view.close()
    assert view._operation is None
    assert not cache._events_manager._gap_handlers
    print(f"verified periodic CQC reload and session close on v{session._protocol_version} {session.format}")
