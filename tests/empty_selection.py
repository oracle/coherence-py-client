# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Distinguish empty, absent and nonempty key selections against populated caches."""

from typing import Any
from uuid import uuid4

from coherence import Aggregators, Extractors, Filters, Processors, Session
from coherence.pof import Int32


async def empty_selection(session: Session, service: str) -> None:
    cache: Any = await session.get_cache(f"{service}-selection-{uuid4().hex}")
    number = Int32 if session.format == "pof" else int
    first, second = number(7), number(42)
    count = Aggregators.count()
    minimum = Aggregators.min(Extractors.identity())
    try:
        await cache.put("a", first)
        await cache.put("b", second)
        async with await cache.near() as reader:
            assert await reader.get("a") == first and await reader.get("b") == second
            hits = reader.stats.hits
            change = Processors.conditional_put(Filters.always(), number(99)).and_then(Processors.extract())
            assert [row async for row in await cache.invoke_all(change, keys=set())] == []
            assert await cache.aggregate(count, keys=set()) == number(0)
            assert await cache.aggregate(minimum, keys=set()) is None
            assert await cache.aggregate(count.and_then(minimum), keys=set()) == [number(0), None]
            assert await cache.get("a") == first and await cache.get("b") == second
            assert await reader.get("a") == first and await reader.get("b") == second
            assert reader.stats.hits == hits + 2
        assert await cache.aggregate(count) == number(2)
        assert await cache.aggregate(count, keys={"a"}) == number(1)
        assert {row.key async for row in await cache.invoke_all(Processors.nop())} == {"a", "b"}
        assert {row.key async for row in await cache.invoke_all(change, keys={"b"})} == {"b"}
        assert await cache.get("a") == first and await cache.get("b") == number(99)
        print(f"verified empty selector v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
