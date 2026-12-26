# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise the S1 event rows via public Python APIs in the split-member JVM fixture."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, _pof
from coherence.event import MapEvent, MapLifecycleEvent, MapListener
from coherence.filter import MapEventFilter
from tests.unit.pof_manifest import load_manifest


async def view_events(session: Session, writer: Session, service: str) -> None:
    view = load_manifest()["view"]
    assert view["predicate"] == "gt10" and view["masks"] == {"remove": 0x14, "upsert": 0x29}
    name = service + "-" + uuid4().hex
    cache = await session.get_cache(name)
    producer = await writer.get_cache(name)
    predicate = Filters.greater(Extractors.identity(), _pof.Int32(10))
    events: asyncio.Queue[tuple[str, MapEvent[Any, Any]]] = asyncio.Queue()

    def listener(action: str) -> MapListener[Any, Any]:
        return MapListener().on_any(lambda e: events.put_nowait((action, e)))

    def event_filter(action: str) -> MapEventFilter[Any, Any]:
        return MapEventFilter(view["masks"][action], predicate)

    remove, upsert = listener("remove"), listener("upsert")

    async def subscribe() -> None:
        await cache.add_map_listener(remove, event_filter("remove"), lite=True)
        await cache.add_map_listener(upsert, event_filter("upsert"))

    async def expect(action: str, key: str, before: int | None, after: int | None) -> None:
        label, event = await asyncio.wait_for(events.get(), 5)
        assert (label, event.key) == (action, key), (label, event, action, key)
        kind = "insert" if before is None else "delete" if after is None else "update"
        assert event.description == kind
        old = _pof.Int32(before) if before is not None else None
        new = _pof.Int32(after) if after is not None else None
        if action == "remove":
            # A stronger co-resident subscription may also supply full values.
            assert event.old in (None, old) and event.new in (None, new)
        else:
            assert (event.old, event.new) == (old, new), (label, event, old, new)

    await subscribe()
    assert len(view["events"]) == 8
    for case in view["events"]:
        before, after = case["old"], case["new"]
        if before is not None:
            assert await producer.put("k", _pof.Int32(before)) is None
            if before > 10:
                await expect("upsert", "k", None, before)
        previous = await producer.remove("k") if after is None else await producer.put("k", _pof.Int32(after))
        assert previous == (None if before is None else _pof.Int32(before))
        if case["action"] != "ignore":
            await expect(case["action"], "k", before, after)

        # The S3 same-key marker bounds negative assertions without a sleep.
        await producer.put("k", _pof.Int32(31))
        await expect("upsert", "k", after, 31)
        await producer.remove("k")
        await expect("remove", "k", 31, None)

    await cache.remove_map_listener(upsert, event_filter("upsert"))
    await producer.put("k", _pof.Int32(12))
    await producer.put("k", _pof.Int32(8))
    label, event = await asyncio.wait_for(events.get(), 5)
    assert (label, event.key, event.description) == ("remove", "k", "update")
    assert event._old_value_bytes == event._new_value_bytes == b""
    await cache.remove_map_listener(remove, event_filter("remove"))
    assert events.empty()

    # Equivalent subscriptions share IDs and can be independently detached.
    await subscribe()
    other_remove, other_upsert, public = listener("other-remove"), listener("other-upsert"), listener("public")
    await cache.add_map_listener(other_remove, event_filter("remove"), lite=True)
    await cache.add_map_listener(other_upsert, event_filter("upsert"))
    await cache.add_map_listener(public)

    async def shared_update(action: str, before: int, after: int) -> None:
        old, new = _pof.Int32(before), _pof.Int32(after)
        assert await producer.put("k", new) == old
        wanted = {"public", action, "other-" + action}
        received = [await asyncio.wait_for(events.get(), 5) for _ in wanted]
        assert {label for label, _ in received} == wanted
        for label, event in received:
            assert (event.key, event.description) == ("k", "update")
            if label == "public" or action == "upsert":
                assert (event.old, event.new) == (old, new)

    await shared_update("upsert", 8, 15)
    await shared_update("remove", 15, 7)
    await cache.remove_map_listener(other_upsert, event_filter("upsert"))
    await cache.remove_map_listener(other_remove, event_filter("remove"))
    await cache.remove_map_listener(public)
    await producer.put("k", _pof.Int32(12))
    await expect("upsert", "k", 7, 12)
    await producer.remove("k")
    await expect("remove", "k", 12, None)
    assert events.empty()

    async def snapshot() -> dict[str, _pof.Int32]:
        return {e.key: e.value async for e in await cache.entries(predicate)}

    await producer.put("a", _pof.Int32(12))
    await expect("upsert", "a", None, 12)
    initial = await snapshot()
    await producer.put("a", _pof.Int32(17))
    await expect("upsert", "a", 12, 17)
    assert initial == {"a": _pof.Int32(12)} and initial != await snapshot()

    # Release the cache stream and make changes during the gap. Repair is an
    # explicit authoritative scan, independent of automatic session reconnect.
    for cycle in range(3):
        await cache.release()
        await producer.put("a", _pof.Int32(8))
        await producer.put("b", _pof.Int32(24))
        cache = await session.get_cache(name)
        await subscribe()
        assert await snapshot() == {"b": _pof.Int32(24)}, cycle
        await producer.put("b", _pof.Int32(33))
        await expect("upsert", "b", 24, 33)
        assert await snapshot() == {"b": _pof.Int32(33)}

    await cache.remove_map_listener(upsert, event_filter("upsert"))
    await cache.remove_map_listener(remove, event_filter("remove"))
    destroyed = asyncio.Event()
    cache.on(MapLifecycleEvent.DESTROYED, lambda _: destroyed.set())
    await producer.truncate()
    assert await producer.size() == 0
    await producer.put("a", _pof.Int32(16))
    await producer.destroy()
    # Wait for the independent subscriber to observe server-side destruction.
    await asyncio.wait_for(destroyed.wait(), 5)
    producer = await writer.get_cache(name)
    cache = await session.get_cache(name)
    await subscribe()
    assert await snapshot() == {}
    await producer.put("a", _pof.Int32(22))
    await expect("upsert", "a", None, 22)
    assert await snapshot() == {"a": _pof.Int32(22)}
    await cache.remove_map_listener(upsert, event_filter("upsert"))
    await cache.remove_map_listener(remove, event_filter("remove"))
    assert events.empty()
    print(f"verified eight S3 transitions, sharing, repairs and recreation on v{session._protocol_version} {service}")
