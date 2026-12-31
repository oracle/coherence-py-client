# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""POF front refresh with independent peer writes, local fences and real stream loss."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import CacheOptions, NearCacheOptions, PofFrame, Session
from coherence.event import MapListener


async def near_refresh(session: Session, writer: Session, service: str) -> None:
    for encoded in (False, True):
        mode = "encoded" if encoded else "typed"
        name = f"{service}-{uuid4().hex}"
        options = NearCacheOptions(mode="refresh", encoded=encoded, high_units_memory=64)
        parent: Any = await session.get_cache(name, CacheOptions(near_cache_options=options))
        peer = await writer.get_cache(name)
        front = parent.encoded() if encoded else parent
        stats = parent.near_cache_stats
        changes: asyncio.Queue[bytes] = asyncio.Queue()
        listener: MapListener[Any, Any] = MapListener().on_any(lambda event: changes.put_nowait(event._new_value_bytes))
        await parent.add_map_listener(listener, lite=True)
        null = PofFrame(bytes.fromhex("1564"))
        try:
            async with asyncio.timeout(30):
                await peer.put("a", "one")
                await changes.get()
                assert stats.size == 0
                rows = {e.key: e.value async for e in await front.get_all({"a", "b"})}
                assert rows == {"a": PofFrame(bytes.fromhex("154e036f6e65")) if encoded else "one"}
                assert stats.size == 1 and stats.bytes == 10
                await peer.put("a", "changed")
                data = await changes.get()
                assert stats.size == 1 and stats.bytes == 4 + len(data) == 14
                assert await front.get("a") == (PofFrame(data) if encoded else "changed")
                assert stats.hits == 1
                await peer.encoded().put("a", null)
                data = await changes.get()
                assert data == (null.data if session._protocol_version else b"")
                retained = encoded and bool(data)
                assert stats.bytes == (6 if retained else 0)
                assert await front.get("a") == (null if encoded else None)
                assert stats.hits == 1 + int(retained)
                await peer.put("a", "again")
                await changes.get()
                await front.get("a")
                assert stats.size == 1
                await peer.put("a", "x" * 100)
                await changes.get()
                assert stats.size == stats.bytes == 0
                await front.put("a", null if encoded else "local")
                await changes.get()
                assert stats.size == 0
                assert await front.get("a") == (null if encoded else "local")
                manager = parent._events_manager
                generation = manager._generation
                stream = parent._stream_handler._stream if session._protocol_version else manager._event_stream
                stream.cancel()
                while manager._generation == generation:
                    await asyncio.sleep(0.01)
                await manager._wait_ready()
                assert stats.size == stats.bytes == 0
                await front.get("a")
                hits = stats.hits
                await peer.put("a", "after")
                data = await changes.get()
                assert await front.get("a") == (PofFrame(data) if encoded else "after")
                assert stats.hits == hits + 1
                await peer.remove("a")
                await changes.get()
                assert stats.size == stats.bytes == 0
                assert await front.get("a") is None
        finally:
            await parent.release()
            await peer.release()
        print(f"verified {mode} refresh on v{session._protocol_version} pof to {service}")
