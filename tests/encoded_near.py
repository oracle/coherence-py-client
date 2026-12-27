# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Live invalidation and recovery for an encoded-only POF front."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import CacheOptions, NearCacheOptions, PofFrame, Session
from coherence.event import MapListener
from coherence.pof import PofError
from tests.pof_frames import account_frames


async def encoded_near(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    options = NearCacheOptions(mode="invalidate", encoded=True, high_units_memory=1024)
    parent: Any = await session.get_cache(name, CacheOptions(near_cache_options=options))
    peer = await writer.get_cache(name)
    raw = parent.encoded()
    stats = parent.near_cache_stats
    changes: asyncio.Queue[str] = asyncio.Queue()
    listener: MapListener[Any, Any] = MapListener().on_any(lambda event: changes.put_nowait(event.description))
    await parent.add_map_listener(listener, lite=True)
    null = PofFrame(bytes.fromhex("1564"))
    # Unknown type 10003 can be passed through on POF storage. Conversion on
    # Java storage requires a registered type. Neither is registered locally.
    value = PofFrame(bytes.fromhex("15939c010040")) if service == "pof" else account_frames()[0]
    try:
        async with asyncio.timeout(30):
            await raw.put_all({"a": value, "b": null})
            assert [await changes.get(), await changes.get()] == ["insert", "insert"]
            rows = {e.key: e.value async for e in await raw.get_all({"a", "b", "missing"})}
            assert rows == {"a": value, "b": null}
            assert stats.size == 2 and stats.bytes == 8 + len(value.data) + len(null.data)
            assert await parent.encoded().get("a") == value and await raw.get("b") == null
            assert stats.hits == 2 and stats.misses == 3
            try:
                await parent.get("a")
            except PofError:
                pass
            else:
                raise AssertionError("Typed read returned a value without a registration")
            assert stats.hits == 2 and stats.size == 2
            await peer.put_all({"a": "new"})
            assert await changes.get() == "update"
            assert stats.size == 1 and stats.invalidations == 1
            assert await raw.get("a") == PofFrame(bytes.fromhex("154e036e6577"))
            await parent.put("a", "local")
            assert stats.size == 1
            assert await changes.get() == "update"
            assert await raw.get("a") == PofFrame(bytes.fromhex("154e056c6f63616c"))
            manager = parent._events_manager
            generation = manager._generation
            stream = parent._stream_handler._stream if session._protocol_version else manager._event_stream
            stream.cancel()
            while manager._generation == generation:
                await asyncio.sleep(0.01)
            await manager._wait_ready()
            assert stats.size == stats.bytes == 0
            assert await raw.get("b") == null
            assert await raw.put("b", value) == null
            assert stats.size == 0
            assert await changes.get() == "update"
            assert await raw.get("b") == value
            await peer.truncate()
            while stats.size:
                await asyncio.sleep(0.01)
            assert await raw.get("b") is None
    finally:
        await parent.release()
        await peer.release()
    print(f"verified encoded near cache on v{session._protocol_version} to {service}")
