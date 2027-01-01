# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Natural and synthetic selections retain their independent lifecycle."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import EventOrigin, Filters, Session
from coherence.event import MapListener
from coherence.filter import MapEventFilter


async def event_origins(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-origins-{uuid4().hex}"
    cache = await session.get_cache(name)
    source = await peer.get_cache(name)
    events: asyncio.Queue[Any] = asyncio.Queue()
    listeners: list[Any] = []
    try:
        for origin in (EventOrigin.NATURAL, EventOrigin.SYNTHETIC, EventOrigin.BOTH):
            selector = Filters.cache_event(MapEventFilter.DELETED, origin=origin)
            listener = MapListener().on_any(lambda event, origin=origin: events.put_nowait((origin, event)))
            await cache.add_map_listener(listener, selector)
            listeners.append((listener, selector))
        async with asyncio.timeout(30):
            for cycle in range(2):
                if cycle:
                    cache._events_manager._disconnect()
                    await cache._events_manager._reconnect()
                for synthetic in (False, True):
                    await source.put("k", "value", ttl=500 if synthetic else 0)
                    if not synthetic:
                        await source.remove("k")
                    expected = {EventOrigin.BOTH, EventOrigin.SYNTHETIC if synthetic else EventOrigin.NATURAL}
                    while expected:
                        origin, event = await events.get()
                        assert origin in expected
                        expected.remove(origin)
                        assert (event.key, event.old, event.new, event.synthetic, event.priming) == (
                            "k",
                            "value",
                            None,
                            synthetic,
                            False,
                        )
                    assert events.empty()
        for listener, selector in listeners:
            await cache.remove_map_listener(listener, selector)
        assert await source.put("reuse", "ok") is None
        assert await cache.get("reuse") == "ok"
        print(f"verified event origins v{session._protocol_version} {session.format} to {service}")
    finally:
        await source.release()
        await cache.release()
