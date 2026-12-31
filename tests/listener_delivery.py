# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Overlap, independent removal and recovery through public cache listeners."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Filters, Session, pof
from coherence.event import MapListener


async def listener_delivery(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-listener-union-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    source: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    received: list[tuple[str, Any]] = []
    signal = asyncio.Event()

    def accept(label: str) -> Any:
        def callback(event: Any) -> None:
            if event.key == "a":
                received.append((label, event.new))
                signal.set()

        return callback

    common = MapListener().on_any(accept("common"))
    other = MapListener().on_any(accept("other"))
    selected = Filters.event(Filters.always(), 2)

    async def update(n: int, copies: int = 2) -> None:
        received.clear()
        signal.clear()
        await source.put("a", number(n))
        async with asyncio.timeout(10):
            while len(received) < copies:
                await signal.wait()
                signal.clear()
            # The independent read is a barrier after the writer's acknowledged update.
            assert await source.get("a") == number(n)
            await asyncio.sleep(0)
        assert sorted(received) == sorted(
            [("common", number(n)), ("other", number(n))] if copies == 2 else [("other", number(n))]
        )

    try:
        await source.put("a", number(0))
        await cache.add_map_listener(common, "a")
        await cache.add_map_listener(common, selected)
        await cache.add_map_listener(common)
        await cache.add_map_listener(other)
        await update(1)
        await update(2)
        cache._events_manager._disconnect()
        await cache._events_manager._reconnect()
        await update(3)
        await cache.remove_map_listener(common, "a")
        await update(4)
        await cache.remove_map_listener(common, selected)
        await update(5)
        await cache.remove_map_listener(common)
        await update(6, 1)
        await cache.remove_map_listener(other)
        assert await cache.get("a") == number(6)
        print(f"verified listener delivery v{session._protocol_version} {session.format} to {service}")
    finally:
        await source.release()
        await cache.release()
