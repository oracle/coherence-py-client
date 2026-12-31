# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Targeted initial values, overlapping owner removal and acknowledged recovery."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Filters, Session, pof
from coherence.event import MapListener


async def priming_owners(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-prime-owners-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    source: Any = await peer.get_cache(name)
    value = pof.Int32 if session.format == "pof" else int
    observed: list[tuple[str, Any, bool, Any]] = []
    changed = asyncio.Event()

    def listener(label: str, prime: bool = True) -> MapListener[Any, Any]:
        def record(event: Any) -> None:
            observed.append((label, event.key, event.priming, event.new))
            changed.set()

        return MapListener(priming=prime).on_any(record)

    async def take(expected: list[tuple[str, Any, bool, Any]]) -> None:
        async with asyncio.timeout(10):
            while len(observed) < len(expected):
                changed.clear()
                await changed.wait()
            assert sorted(observed) == sorted(expected), observed
            observed.clear()

    normal = listener("normal", False)
    first = listener("first")
    second = listener("second")
    batch = Filters.for_keys(Filters.always(), ["a", "b"])
    try:
        await source.put("a", value(7))
        await source.put("b", None)
        await cache.add_map_listener(normal, "a")
        await cache.add_map_listener(first, "a")
        await take([("first", "a", True, value(7))])
        await cache.add_map_listener(second, "a")
        await take([("second", "a", True, value(7))])
        await cache.add_map_listener(second, batch)
        await take([("second", "a", True, value(7)), ("second", "b", True, None)])
        await source.put("a", value(8))
        await take([(label, "a", False, value(8)) for label in ("normal", "first", "second")])
        await cache.remove_map_listener(second, batch)
        await cache.remove_map_listener(first, "a")
        await source.put("a", value(9))
        await take([(label, "a", False, value(9)) for label in ("normal", "second")])
        await cache.remove_map_listener(second, "a")
        cache._events_manager._disconnect()
        await cache._events_manager._reconnect()
        await source.put("a", value(10))
        await take([("normal", "a", False, value(10))])
        await cache.remove_map_listener(normal, "a")
        assert await cache.get("a") == value(10) and await source.get("a") == value(10)
        await source.put("c", value(20))
        await cache.add_map_listener(first, "c", lite=True)
        await take([("first", "c", True, value(20))])
        await cache.add_map_listener(normal, "c")
        await source.put("c", value(21))
        await take([(label, "c", False, value(21)) for label in ("normal", "first")])
        await cache.remove_map_listener(first, "c")
        await source.put("c", value(22))
        await take([("normal", "c", False, value(22))])
        await cache.remove_map_listener(normal, "c")
        print(f"verified priming owners v{session._protocol_version} {session.format} to {service}")
    finally:
        await source.release()
        await cache.release()
