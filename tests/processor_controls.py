# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Live POF processor controls and test-only Java Versionable binding."""

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters
from coherence import Processors as P
from coherence import Session
from coherence._pof import Int32, Int64
from coherence.event import MapListener
from coherence.pof import PofContext, PofWriter
from coherence.processor import PropertyManipulator
from tests.near_invalidation import front


@dataclass(frozen=True)
class Item:
    score: int
    version: int


def register_item(context: PofContext) -> None:
    def write(writer: PofWriter, item: Item) -> None:
        writer.write_int32(0, item.score)
        writer.write_int32(1, item.version)

    context.register(10005, Item, versionable=True, read=lambda r: Item(r.read_int32(0), r.read_int32(1)), write=write)


async def processor_controls(session: Session, service: str) -> None:
    cache = await front(session, f"{service}-{uuid4().hex}")
    a, b = Int32(1), Int64(1)

    async def bulk(ctrl: Any, **kwargs: Any) -> dict[Any, Any]:
        return {e.key: e.value async for e in await cache.invoke_all(ctrl, **kwargs)}

    # Drain both insert events before measuring the resident invalidation.
    inserted: asyncio.Queue[Any] = asyncio.Queue()

    async def on_insert(event: Any) -> None:
        inserted.put_nowait(event.key)

    listener = MapListener().on_inserted(on_insert)
    await cache.add_map_listener(listener, lite=True)
    try:
        await cache.put_all({a: Int32(7), b: Int32(9)})
        async with asyncio.timeout(15):
            assert {await inserted.get(), await inserted.get()} == {a, b}
    finally:
        await cache.remove_map_listener(listener)
    assert await cache.invoke(a, P.nop()) is True
    assert await cache.invoke(a, P.touch()) is None
    assert await cache.invoke(a, P.preload()) is None
    assert await cache.invoke(a, P.extract().when(Filters.never())) is None
    assert await cache.invoke(a, P.conditional_put(Filters.never(), Int32(1), True)) == Int32(7)
    assert await cache.invoke(a, P.conditional_remove(Filters.never(), True)) == Int32(7)
    assert await bulk(P.touch(), keys={a, b}) == {a: None, b: None}
    assert await bulk(P.preload(), keys={a, b}) == {}
    assert await bulk(P.nop(), keys={a, b}) == {a: True, b: True}
    assert await bulk(P.extract().when(Filters.never()), keys={a, b}) == {}
    assert await cache.get(a) == Int32(7)
    assert await cache.get(b) == Int32(9)
    stats = cache.near_cache_stats
    assert stats.size == 2
    previous = stats.invalidations
    assert await cache.invoke(a, P.increment(None, Int32(2), True)) == Int32(7)
    assert stats.invalidations > previous
    assert await cache.get(a) == Int32(9)
    assert await cache.invoke(a, P.multiply(None, Int32(2))) == Int32(18)
    assert await cache.get(a) == Int32(18)
    both = P.extract().and_then(P.conditional_put(Filters.always(), Int32(6))).and_then(P.extract())
    assert await cache.invoke(a, both) == [Int32(18), None, Int32(6)]
    assert await bulk(
        P.conditional_remove(Filters.never(), True), filter=Filters.greater(Extractors.identity(), Int32(6))
    ) == {b: Int32(9)}
    assert await bulk(P.conditional_put_all(Filters.always(), {a: Int32(2), b: Int32(5)}), keys={a, b}) == {}
    assert await cache.get(a) == Int32(2)
    assert await cache.get(b) == Int32(5)
    assert await bulk(P.increment(None, Int32(1)).and_then(P.extract()), keys={a, b}) == {
        a: [Int32(3), Int32(3)],
        b: [Int32(6), Int32(6)],
    }
    assert await cache.get(a) == Int32(3)
    assert await cache.get(b) == Int32(6)
    assert await cache.invoke(a, P.conditional_remove(Filters.always(), True)) is None
    assert not await cache.contains_key(a)
    await cache.put("map", {"score": Int32(7), "nested": {"score": Int32(10)}})
    assert await cache.invoke("map", P.update("score", Int32(0))) is True
    assert await cache.invoke("map", P.increment("score", Int32(2))) == Int32(2)
    assert await cache.invoke("map", P.multiply("score", Int32(3), True)) == Int32(2)
    assert await cache.invoke("map", P.update("nested.score", Int32(12))) is True
    assert await cache.get("map") == {"score": Int32(6), "nested": {"score": Int32(12)}}

    if service == "pof":
        # The test-only Versionable uses a POF binding. Keep the Java serialization allowlist unchanged.
        assert await cache.invoke("x", P.versioned_put(Item(7, 1), True, True)) is None
        assert await cache.get("x") == Item(7, 2)
        assert await cache.invoke("x", P.versioned_put(Item(9, 1), False, True)) == Item(7, 2)
        assert await cache.invoke("x", P.increment(PropertyManipulator("Score"), Int32(1))) == Int32(8)
        assert await cache.get("x") == Item(8, 2)
        # A conflict on x must not discard the independent success for y.
        changes = {"x": Item(1, 1), "y": Item(2, 0)}
        assert await bulk(P.versioned_put_all(changes, True, True), keys={"x", "y"}) == {"x": Item(8, 2)}
        assert await cache.get("x") == Item(8, 2)
        assert await cache.get("y") == Item(2, 1)
    await cache.release()
    print(f"PASS processor controls v{session._protocol_version} {service}")
