# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Valid event, comparison, index and nullable write controls remain interoperable."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Processors, Session, pof
from coherence.comparator import ExtractorComparator, SafeComparator
from coherence.event import MapListener


async def control_roles(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-roles-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    received: asyncio.Queue[Any] = asyncio.Queue()
    listener = MapListener().on_any(received.put_nowait)
    selector = Filters.event(Filters.always(), 7)
    index = Extractors.identity()
    try:
        await observer.put("one", number(7))
        await cache.add_map_listener(listener, selector)
        await cache.add_index(index, True, SafeComparator(ExtractorComparator(index)))
        try:
            rows = [row async for row in await cache.entries(Filters.equals(index, number(7)))]
            assert len(rows) == 1 and (rows[0].key, rows[0].value) == ("one", number(7))
            agent = Processors.conditional_put(Filters.always(), None)
            assert await cache.invoke("one", Processors.priority(agent)) is None
            async with asyncio.timeout(10):
                event = await received.get()
            assert event.key == "one" and event.new is None and event.old == number(7)
            assert await observer.contains_key("one") and await observer.get("one") is None
            assert await cache.invoke("one", Processors.conditional_put_all(Filters.always(), {})) is None
            assert await observer.contains_key("one")
        finally:
            await cache.remove_index(index)
            await cache.remove_map_listener(listener, selector)
        await cache.put("reuse", number(43))
        assert await observer.get("reuse") == number(43)
        print(f"verified control roles v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
