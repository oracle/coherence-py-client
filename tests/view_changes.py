# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare the three local change streams while an independent writer changes the source."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewCapacityError, ViewChange, ViewChangeKind, ViewSubscription, pof


async def view_changes(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-changes-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    manager = cache._events_manager
    portable = session.format == "pof"
    number = pof.Int32 if portable else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    kind = ViewChangeKind

    def last(value: Any) -> Any:
        digit = (value.value if portable else value) % 10
        return number(digit) if digit else None

    async def expect(
        stream: ViewSubscription[Any, Any],
        change: ViewChangeKind,
        key: str | None = None,
        old: Any = None,
        new: Any = None,
    ) -> None:
        async with asyncio.timeout(5):
            assert await anext(stream) == ViewChange(change, generation, key, old, new)

    try:
        await peer.put("a", number(11))
        async with (
            asyncio.timeout(30),
            await cache.view(predicate) as full,
            await cache.key_view(predicate) as membership,
            await cache.projected_view(predicate, last) as projected,
        ):
            initial_routes = set(manager._filter_map)
            generation = full.metrics.generation
            async with (
                full.changes() as rows,
                membership.changes() as keys,
                projected.changes() as results,
                full.changes(max_pending=2) as slow,
            ):
                await expect(rows, kind.INSERT, "a", new=number(11))
                await expect(keys, kind.INSERT, "a")
                await expect(results, kind.INSERT, "a", new=number(1))
                for stream in (rows, keys, results):
                    await expect(stream, kind.SYNCHRONIZED)
                await peer.put("a", number(21))
                await expect(rows, kind.UPDATE, "a", number(11), number(21))
                try:
                    await anext(slow)
                except ViewCapacityError:
                    assert slow.closed
                else:
                    raise AssertionError("A slow consumer exposed a partial image")
                await peer.put("a", number(20))
                await expect(rows, kind.UPDATE, "a", number(21), number(20))
                await expect(results, kind.UPDATE, "a", number(1), None)
                await peer.put("a", number(1))
                await expect(rows, kind.DELETE, "a", old=number(20))
                await expect(keys, kind.DELETE, "a")
                await expect(results, kind.DELETE, "a")
                await peer.put("a", number(13))
                await expect(rows, kind.INSERT, "a", new=number(13))
                await expect(keys, kind.INSERT, "a")
                await expect(results, kind.INSERT, "a", new=number(3))
                assert set(manager._filter_map) == initial_routes

                manager._disconnect()
                for stream in (rows, keys, results):
                    await expect(stream, kind.RESET)
                await peer.remove("a")
                await peer.put("b", number(14))
                await manager._reconnect()
                generation += 1
                await expect(rows, kind.INSERT, "b", new=number(14))
                await expect(keys, kind.INSERT, "b")
                await expect(results, kind.INSERT, "b", new=number(4))
                for stream in (rows, keys, results):
                    await expect(stream, kind.SYNCHRONIZED)
                await peer.remove("b")
                await expect(rows, kind.DELETE, "b", old=number(14))
                await expect(keys, kind.DELETE, "b")
                await expect(results, kind.DELETE, "b", old=number(4))
            assert full.ready and membership.ready and projected.ready
            assert set(manager._filter_map) == initial_routes
        assert not manager._filter_map
    finally:
        await cache.release()
        await peer.release()
    print(f"verified local view changes on v{session._protocol_version} {session.format} to {service}")
