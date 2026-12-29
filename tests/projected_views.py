# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare local projections with a separate writer's original filtered entries."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewStatus, pof


async def projected_views(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-projected-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    portable = session.format == "pof"
    number = pof.Int32 if portable else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    manager = cache._events_manager
    codec = session._serializer

    def project(value: Any) -> Any:
        last = (value.value if portable else value) % 10
        if not last:
            return None
        return pof.Int64(2**53 + last) if portable else str(last)

    async def check(**values: int) -> None:
        original = {k: number(v) for k, v in values.items()}
        assert {e.key: e.value async for e in await peer.entries(filter=predicate)} == original
        expected = {k: project(v) for k, v in original.items()}
        async with asyncio.timeout(5):
            while True:
                await view.wait_ready()
                await full.wait_ready()
                if (
                    not view.metrics.pending_keys
                    and {e.key: e.value for e in await view.snapshot()} == expected
                    and {e.key: e.value for e in await full.snapshot()} == original
                ):
                    break
                await asyncio.sleep(0.01)
        assert await view.size() == len(expected)
        assert view.metrics.resident_bytes == sum(
            len(codec.serialize_key(k)) + (len(codec.serialize(v)) if v is not None else 0) for k, v in expected.items()
        )
        for key, result in expected.items():
            assert await view.contains_key(key) and await view.get(key) == result

    try:
        await peer.put("a", number(11))
        await peer.put("b", number(5))
        async with asyncio.timeout(30), await cache.view(predicate) as full:
            async with await cache.projected_view(predicate, project) as view:
                assert [(g.target.mask, g.options[0]) for g in manager._filter_map.values()] == [
                    (0x14, True),
                    (0x29, False),
                ]
                await check(a=11)
                await peer.put("a", number(12))
                await check(a=12)
                await peer.put("a", number(22))  # Source changes, same projection.
                await check(a=22)
                await peer.put("b", number(20))
                await check(a=22, b=20)
                await peer.put("a", number(5))
                await check(b=20)
                assert not await view.contains_key("a") and await view.get("a") is None
                await peer.remove("b")
                await check()
                manager._disconnect()
                assert view.status == ViewStatus.RECOVERING
                await peer.put("missed", number(13))
                await manager._reconnect()
                await check(missed=13)
                assert view.metrics.resync_count == 1
                await peer.truncate()
                await check()
                await peer.put("short", number(14), ttl=1000)
                await check(short=14)
                async with asyncio.timeout(5):
                    while await peer.contains_key("short"):
                        await asyncio.sleep(0.02)
                await check()
            assert view.status == ViewStatus.CLOSED
            await peer.put("sibling", number(15))
            async with asyncio.timeout(5):
                while await full.get("sibling") != number(15):
                    await asyncio.sleep(0.01)
        assert not manager._filter_map
        await peer.put("null", None)
        async with await cache.projected_view(Filters.always(), lambda value: value is None) as flags:
            assert await flags.get("null") is True and await flags.get("sibling") is False
    finally:
        await cache.release()
        await peer.release()
    print(f"verified projected view on v{session._protocol_version} {session.format} to {service}")
