# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Restricted streams retain omissions, nulls and independent source contents."""

from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Processors, Session, pof


async def query_membership(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-membership-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    source = {"a": number(7), "b": number(3), "foreign": number(42), "null": None}
    try:
        for key, value in source.items():
            await observer.put(key, value)
        selector = Filters.for_keys(Filters.greater(Extractors.identity(), number(6)), ["a", "b", "missing"])
        assert [key async for key in await cache.keys(selector)] == ["a"]
        assert [value async for value in await cache.values(selector)] == [number(7)]
        rows = [row async for row in await cache.entries(selector)]
        assert [(row.key, row.value) for row in rows] == [("a", number(7))]
        nullable = Filters.for_keys(Filters.always(), ["a", "null", "missing"])
        rows = [row async for row in await cache.entries(nullable)]
        assert {row.key: row.value for row in rows} == {"a": number(7), "null": None}
        assert sorted([value is None async for value in await cache.values(nullable)]) == [False, True]
        selected = {"a", "null", "missing"}
        bulk = [row async for row in await cache.get_all(selected)]
        assert {row.key: row.value for row in bulk} == {"a": number(7), "null": None}
        results = [row async for row in await cache.invoke_all(Processors.extract(), keys=selected)]
        assert all(row.key in selected and row.value == source.get(row.key) for row in results)
        assert any(row.key == "a" for row in results)
        for method in (cache.keys, cache.entries, cache.values):
            assert [row async for row in await method(Filters.for_keys(Filters.always(), []))] == []
        for key, value in source.items():
            assert await observer.contains_key(key) and await observer.get(key) == value
        assert not await observer.contains_key("missing")
        print(f"verified query membership v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
