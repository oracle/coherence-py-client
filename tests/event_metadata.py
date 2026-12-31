# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Observe server flags on live key and filter subscriptions across a stream gap."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import NearCacheOptions, Session, pof
from coherence.event import MapEvent, MapListener
from tests.near_invalidation import front


async def event_metadata(session: Session, writer: Session, service: str) -> None:
    async with asyncio.timeout(30), asyncio.TaskGroup() as group:
        group.create_task(_priming(session, writer, service))
        for key_only in (True, False):
            group.create_task(_deletions(session, writer, service, key_only))
    print(f"verified event flags on v{session._protocol_version} {session.format} to {service}")


async def _priming(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    peer = await writer.get_cache(name)
    events: asyncio.Queue[MapEvent[Any, Any]] = asyncio.Queue()
    try:
        await peer.put("k", "initial")
        listener = MapListener(priming=True).on_any(events.put_nowait)
        await cache.add_map_listener(listener, "k")
        first = await events.get()
        assert first.key == "k" and first.new == "initial"
        assert first.priming and first.synthetic
        assert first.expired is (False if session._protocol_version else None)
        await peer.put("k", "changed")
        second = await events.get()
        assert second.key == "k" and second.new == "changed"
        assert not second.priming and not second.synthetic
        await cache.remove_map_listener(listener, "k")
    finally:
        await cache.release()
        await peer.release()


async def _deletions(session: Session, writer: Session, service: str, key_only: bool) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name) if key_only else await front(session, name)
    peer = await writer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    target = "k" if key_only else None
    events: asyncio.Queue[tuple[str, MapEvent[Any, Any]]] = asyncio.Queue()

    def listener(label: str) -> MapListener[Any, Any]:
        return MapListener().on_any(lambda event: events.put_nowait((label, event)))

    async def expect(kind: str, *, shared: bool = False, expiry: bool = False) -> None:
        labels = {"lite", "full"} if shared else {"lite"}
        received = [await events.get() for _ in labels]
        assert {label for label, _ in received} == labels
        for label, event in received:
            assert (event.key, event.description) == ("k", kind)
            assert event.expired is (expiry if session._protocol_version else None)
            assert event.synthetic is expiry and not event.priming
            if not shared:
                assert not event._new_value_bytes and not event._old_value_bytes
            elif label == "full" and kind == "delete":
                assert event.old == number(15 if expiry else 16) and event.new is None

    try:
        lite, full = listener("lite"), listener("full")
        await cache.add_map_listener(lite, target, lite=True)
        # A real expiry is synthetic. Invalidating fronts must forget
        # the mapping. An explicitly listener-free reader may still hit it.
        async with await cache.near(NearCacheOptions(mode="none", high_units=1, ttl=30000)) as stale:
            await peer.put("k", number(12), ttl=1000)
            await expect("insert")
            if not key_only:
                assert await cache.get("k") == number(12)
            assert await stale.get("k") == number(12)
            await expect("delete", expiry=True)
            assert not await peer.contains_key("k")
            if not key_only:
                assert cache.near_cache_stats.size == 0
            assert await stale.get("k") == number(12)
            await peer.put("k", number(13))
            await expect("insert")
            assert await stale.get("k") == number(12)
            assert stale.stats.hits == 2
        if not key_only:
            assert await cache.get("k") == number(13)
            assert cache.near_cache_stats.size == 1
        await peer.remove("k")
        await expect("delete")
        if not key_only:
            assert cache.near_cache_stats.size == 0

        # A full listener upgrades the same registration. Restore both logical
        # listeners and compare their metadata after a real re-subscription.
        await cache.add_map_listener(full, target)
        await peer.put("k", number(14))
        await expect("insert", shared=True)
        manager = cache._events_manager
        manager._disconnect()
        await manager._reconnect()
        await peer.put("k", number(15), ttl=1000)
        await expect("update", shared=True)
        await expect("delete", shared=True, expiry=True)
        await peer.put("k", number(16))
        await expect("insert", shared=True)
        await peer.remove("k")
        await expect("delete", shared=True)
        assert events.empty()
        await cache.remove_map_listener(lite, target)
        await cache.remove_map_listener(full, target)
    finally:
        await cache.release()
        await peer.release()
