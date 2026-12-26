# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Hold the real subscription and query barriers while an independent session writes."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheView, Extractors, Filters, Session, ViewStatus, _pof
from coherence._repair import RepairQuery
from coherence.event import MapEvent
from tests.unit.pof_manifest import load_manifest


async def cache_views(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    peer = await writer.get_cache(name)
    number = _pof.Int32 if session.format == "pof" else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    masks = load_manifest()["view"]["masks"]
    manager = cache._events_manager
    send, mark, read = manager._send, CacheView._mark, RepairQuery.read
    seen: asyncio.Queue[str] = asyncio.Queue()
    routes: list[tuple[int, bool]] = []
    queries: list[set[str] | None] = []

    def record(view: CacheView[Any, Any], event: MapEvent[Any, Any]) -> None:
        mark(view, event)
        assert view.status == ViewStatus.STARTING
        seen.put_nowait(event.key)

    async def change(key: str, value: int | None) -> None:
        if value is None:
            await peer.remove(key)
        else:
            await peer.put(key, number(value))
        assert await asyncio.wait_for(seen.get(), 5) == key

    async def acknowledge(group: Any, subscribe: bool) -> None:
        await send(group, subscribe)
        if subscribe:
            routes.append((group.target.mask, group.options[0]))
            assert not queries
            await change("a", 1 if len(routes) == 1 else 15)

    async def query(owner: Any, keys: Any = None) -> Any:
        assert routes == [(masks["remove"], True), (masks["upsert"], False)]
        rows = await read(owner, keys)
        queries.append(None if keys is None else set(keys))
        if len(queries) == 1:
            await change("a", 16)
            await change("a", 17)
            await change("b", 21)
        elif len(queries) == 2:
            await change("b", None)
            await change("a", 18)
        return rows

    await peer.put("a", number(12))
    await peer.put("outside", number(99))
    with (
        patch.object(manager, "_send", acknowledge),
        patch.object(CacheView, "_mark", record),
        patch.object(RepairQuery, "read", query),
    ):
        first = await cache.view(predicate)
    assert queries == [None, {"a", "b"}, {"a", "b"}]
    assert first.status == ViewStatus.READY
    assert seen.empty()
    reference = {e.key: e.value async for e in await cache.entries(filter=predicate)}
    assert {e.key: e.value for e in await first.snapshot()} == reference == {"a": number(18), "outside": number(99)}
    async with await cache.view(predicate) as sibling:
        await first.close()
        await first.close()
        assert len(manager._filter_map) == 2
        await peer.put("a", number(19))
        async with asyncio.timeout(5):
            while await sibling.get("a") != number(19):
                await asyncio.sleep(0.01)
    assert await cache.get("a") == number(19)
    assert not manager._gap_handlers
    assert not manager._filter_map
    assert not manager._filter_id_listener_group_map
    print(f"verified view barriers and shared lifetimes on v{session._protocol_version} {session.format} to {service}")
