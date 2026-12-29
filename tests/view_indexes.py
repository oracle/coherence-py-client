# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check each local bucket against a snapshot and an independent filtered query."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewCapacityError, ViewIndex, pof


async def view_indexes(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-view-index-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    manager = cache._events_manager
    codec = session._serializer
    portable = session.format == "pof"
    number = pof.Int32 if portable else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    first, second = (pof.Int32(1), pof.Int64(1)) if portable else (1, True)
    frame = codec.serialize_key

    def project(value: Any) -> Any:
        n = value.value if portable else value
        if n % 10 == 0:
            return None
        return first if n < 20 else second

    async def compare(index: ViewIndex[Any, Any]) -> None:
        expected = {frame(e.key): codec.serialize(project(e.value)) async for e in await peer.entries(filter=predicate)}
        async with asyncio.timeout(5):
            while True:
                await view.wait_ready()
                image = {frame(e.key): codec.serialize(e.value) for e in await view.snapshot()}
                if image == expected and not view.metrics.pending_keys:
                    break
                await asyncio.sleep(0.01)
        assert index.generation == view.metrics.generation and index.resident_bytes == view.metrics.resident_bytes
        for value in (first, second, None, "absent"):
            assert sorted(frame(key) for key in await index.keys(value)) == sorted(
                k for k, v in image.items() if v == codec.serialize(value)
            )

    try:
        for key, value in ((first, 11), (second, 11), ("other", 21), ("null", 20), ("outside", 1)):
            await peer.put(key, number(value))
        with (
            patch.object(cache, "add_index", side_effect=AssertionError("server add")),
            patch.object(cache, "remove_index", side_effect=AssertionError("server remove")),
        ):
            async with asyncio.timeout(30), await cache.projected_view(predicate, project) as view:
                before = set(manager._filter_map)
                async with await view.index() as idx, await view.index(max_bytes=view.metrics.resident_bytes) as small:
                    await compare(idx)
                    assert sorted(map(frame, await small.keys(first))) == sorted(map(frame, (first, second)))
                    await peer.put("outside", number(12))
                    await compare(idx)
                    assert small.closed and small.resident_bytes == 0
                    try:
                        await small.keys(first)
                    except ViewCapacityError:
                        pass
                    else:
                        raise AssertionError("Overflow retained a partial index")
                    await peer.put(first, number(21))
                    await compare(idx)
                    await peer.put(second, number(20))
                    await compare(idx)
                    await peer.put("other", number(2))
                    await compare(idx)
                    await peer.remove("null")
                    await compare(idx)
                    assert set(manager._filter_map) == before
                    manager._disconnect()
                    assert idx.closed
                    await peer.put("missed", number(21))
                    await manager._reconnect()
                    await view.wait_ready()
                    try:
                        await idx.keys(second)
                    except ConnectionError:
                        pass
                    else:
                        raise AssertionError("Reused a stale index")
                    async with await view.index() as fresh:
                        assert fresh.generation > idx.generation
                        await compare(fresh)
                    assert fresh.closed and view.ready and await view.contains_key("missed")
                assert view.ready and set(manager._filter_map) == before
        assert not manager._filter_map
    finally:
        await cache.release()
        await peer.release()
    print(f"verified local view index on v{session._protocol_version} {session.format} to {service}")
