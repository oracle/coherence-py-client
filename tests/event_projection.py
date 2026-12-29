# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check original and projected events from the same writes, before and after stream loss."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, ProjectedEvent, Session, pof
from coherence.event import MapEvent, MapListener


async def event_projection(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-projection-{uuid4().hex}"
    cache = await session.get_cache(name)
    peer = await writer.get_cache(name)
    rows: asyncio.Queue[tuple[str, MapEvent[Any, Any] | ProjectedEvent[Any, Any]]] = asyncio.Queue()

    def ordinary(label: str) -> MapListener[Any, Any]:
        return MapListener().on_any(lambda event: rows.put_nowait((label, event)))

    def length(value: str | None) -> Any:
        if value is None:
            return None
        return pof.Int32(len(value)) if session.format == "pof" else len(value)

    async def expect(kind: str, old: str | None, new: str | None, *projections: str) -> None:
        # Original and projected events can arrive in either order.
        pending = {"key", "all", *projections}
        while pending:
            label, event = await rows.get()
            assert label in pending, (label, pending)
            pending.remove(label)
            assert (event.type.value, event.name, event.key) == (kind, name, "k")
            assert not event.priming and not event.synthetic
            assert event.expired is (False if session._protocol_version else None)
            if label in projections:
                assert isinstance(event, ProjectedEvent)
                assert (event.old, event.new) == (length(old), length(new)), event
            else:
                assert (event.old, event.new) == (old, new), event

    try:
        async with asyncio.timeout(30), await cache.near() as near:
            key, all_entries = ordinary("key"), ordinary("all")
            await cache.add_map_listener(key, "k")
            await cache.add_map_listener(all_entries)
            extractor = Extractors.extract("length()")
            first = await cache.listen_projected(extractor, lambda e: rows.put_nowait(("one", e)))
            second = await cache.listen_projected(extractor, lambda e: rows.put_nowait(("two", e)))
            await peer.put("k", "hello")
            await expect("insert", None, "hello", "one", "two")
            assert await near.get("k") == "hello"
            await first.close()
            assert first.closed and not second.closed
            assert await near.get("k") == "hello" and near.stats.hits == 1
            await peer.put("k", "world!!")
            await expect("update", "hello", "world!!", "two")
            assert near.stats.size == 0 and await near.get("k") == "world!!"
            manager = cache._events_manager
            manager._disconnect()
            await manager._reconnect()
            await peer.put("k", "two")
            await expect("update", "world!!", "two", "two")
            await peer.remove("k")
            await expect("delete", "two", None, "two")
            await second.close()
            await second.close()
            await peer.put("k", "after")
            await expect("insert", None, "after")
            predicate = Filters.equals(Extractors.identity(), "last")
            async with await cache.listen_projected(
                extractor, lambda e: rows.put_nowait(("selected", e)), predicate=predicate
            ):
                await peer.put("k", "skipped")
                await expect("update", "after", "skipped")
                await peer.put("k", "last")
                await expect("update", "skipped", "last", "selected")
            await peer.remove("k")
            await expect("delete", "last", None)
            await cache.remove_map_listener(all_entries)
            await cache.remove_map_listener(key, "k")
            assert rows.empty()
    finally:
        await cache.release()
        await peer.release()
    print(f"verified event projection on v{session._protocol_version} {session.format} to {service}")
