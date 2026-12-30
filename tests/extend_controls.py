# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check listener selectors, scheduled tasks and conditional index plans against real members."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import EventOrigin, Extractors, Filters, Processors, Session, pof
from coherence.aggregator import Schedule, Timeout
from coherence.event import MapEvent, MapListener
from coherence.filter import Filter, MapEventFilter
from tests.index_controls import verify_index


async def extend_controls(session: Session, observer: Session, service: str) -> None:
    name = f"{service}-controls-{uuid4().hex}"
    cache = await session.get_cache(name)
    peer = await observer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    identity = Extractors.identity()
    predicate = Filters.greater(identity, number(10))
    values = {"a": number(1), "b": number(11), "c": number(12)}
    try:
        await cache.put_all(values)
        selected = Filters.priority(predicate, Timeout.NONE, 5000, Schedule.FIRST)
        assert sorted([k async for k in await cache.keys(selected)]) == ["b", "c"]
        agent = Processors.priority(Processors.extract(identity), Timeout.NONE, 5000, Schedule.FIRST)
        assert await cache.invoke("c", agent) == number(12)

        async def plan(installed: bool, *keys: str) -> None:
            await verify_index(
                cache,
                peer,
                None,
                Filters.greater(identity, 10),
                True if installed else None,
                keys,
                client_predicate=predicate,
                residual_keys=frozenset(values) if installed else frozenset(),
            )

        await plan(False, "b", "c")
        for forward in (False, True):
            await cache.put_all(values)
            index = Extractors.conditional(predicate, identity, forward_index=forward)
            await cache.add_index(index, ordered=True)
            # Partial coverage. TRACE must retain all three and scan them down to two.
            await plan(True, "b", "c")
            await cache.put_all({"a": number(13), "c": number(2)})
            await plan(True, "a", "b")
            await cache.remove_index(index)
            await plan(False, "a", "b")
    finally:
        await peer.release()
        await cache.destroy()

    async with asyncio.timeout(30):
        await _events(session, observer, name + "-events")
    print(f"verified extend controls on v{session._protocol_version} {session.format} to {service}")


async def _events(session: Session, observer: Session, name: str) -> None:
    cache = await session.get_cache(name)
    peer = await observer.get_cache(name)
    rows: asyncio.Queue[tuple[str, MapEvent[Any, Any]]] = asyncio.Queue()

    async def listen(label: str, target: str | Filter) -> MapListener[Any, Any]:
        listener = MapListener().on_any(lambda event: rows.put_nowait((label, event)))
        await cache.add_map_listener(listener, target)
        return listener

    portable = session.format == "pof"

    async def update(old: str, new: str, *changed: str) -> None:
        await peer.put("k", new)
        pending = {"key", *changed}
        if portable:
            pending.add("semi")
        while pending:
            label, event = await rows.get()
            assert label in pending, (label, pending)
            pending.remove(label)
            assert (event.type.value, event.key, event.old, event.new) == (
                "update",
                "k",
                None if label == "semi" else old,
                new,
            )
            assert not event.synthetic

    try:
        await peer.put("k", "aa")
        change = Filters.value_change("length()")
        first = await listen("change", change)
        second = await listen("shared", change)
        key = await listen("key", "k")
        semi = Filters.semi_lite(MapEventFilter.UPDATED)
        if portable:
            transformed = await listen("semi", semi)
        else:
            try:
                await listen("invalid", semi)
            except TypeError as exc:
                assert "POF" in str(exc)
            else:
                raise AssertionError("JSON accepted a semi-lite listener")
        await update("aa", "bb")
        await update("bb", "ccc", "change", "shared")
        await cache.remove_map_listener(second, change)
        manager = cache._events_manager
        manager._disconnect()
        await manager._reconnect()
        await update("ccc", "dddd", "change")
        await cache.remove_map_listener(first, change)
        await cache.remove_map_listener(key, "k")
        if portable:
            await cache.remove_map_listener(transformed, semi)

        natural = Filters.cache_event(MapEventFilter.DELETED, origin=EventOrigin.NATURAL)
        synthetic = Filters.cache_event(MapEventFilter.DELETED, origin=EventOrigin.SYNTHETIC)
        normal = await listen("natural", natural)
        expiry = await listen("synthetic", synthetic)
        await peer.remove("k")
        label, event = await rows.get()
        assert (label, event.type.value, event.key, event.synthetic) == ("natural", "delete", "k", False)
        await peer.put("k", "ttl", ttl=500)
        label, event = await rows.get()
        assert (label, event.type.value, event.key, event.synthetic) == ("synthetic", "delete", "k", True)
        await cache.remove_map_listener(normal, natural)
        await cache.remove_map_listener(expiry, synthetic)
        assert rows.empty()
    finally:
        await peer.release()
        await cache.destroy()
