# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare fresh, scoped source operations with a peer's independent writes."""

import asyncio
from uuid import uuid4

from coherence import Aggregators, Extractors, Filters, Session, pof


async def view_source(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-view-source-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    portable = session.format == "pof"
    number = pof.Int32 if portable else int
    first, second = (pof.Int32(1), pof.Int64(1)) if portable else (True, 1)
    frame = session._serializer.serialize_key
    predicate = Filters.greater(Extractors.identity(), number(0))
    count = Aggregators.count()
    min_value = Aggregators.min(Extractors.identity())
    try:
        for key, n in ((first, 1), (second, 2), ("out", -1), ("x", 7)):
            await peer.put(key, number(n))
        async with (
            asyncio.timeout(32),
            await cache.key_view(predicate) as keys,
            await cache.projected_view(predicate, lambda v: "local") as projected,
            await cache.view(predicate) as full,
            await cache.extracted_view(predicate, Extractors.identity()) as extracted,
        ):
            predicate.value = number(99)
            assert await projected.get("x") == "local"
            assert await keys.get_from_source("out") is None
            assert await keys.get_all_from_source([]) == ()
            rows = await keys.get_all_from_source([second, "out", first, second, "missing"])
            assert [(frame(r.key), r.value) for r in rows] == [(frame(second), number(2)), (frame(first), number(1))]
            assert await projected.aggregate_from_source(count, keys=[first, first, second, "out"]) == number(2)
            assert await full.aggregate_from_source(count.and_then(min_value), keys=[]) == [number(0), None]
            assert await extracted.aggregate_from_source(count) == number(3)
            assert await extracted.aggregate_from_source(
                count, filter=Filters.less(Extractors.identity(), number(2))
            ) == number(1)
            assert await projected.aggregate_from_source(
                Aggregators.priority(Aggregators.reduce(Extractors.identity())), keys=["x", "out"]
            ) == {"x": number(7)}
            await peer.put("x", number(11))
            row = await projected.get_from_source("x")
            assert row is not None and row.value == number(11)
            assert await projected.get("x") == "local"
            await peer.put(first, number(-1))
            assert await full.get_from_source(first) is None
            assert await keys.aggregate_from_source(count) == number(2)
            rows = await projected.entries_from_source(Filters.greater(Extractors.identity(), number(5)))
            assert [(r.key, r.value) for r in rows] == [("x", number(11))]
            await peer.remove("x")
            assert await keys.get_from_source("x") is None
            assert await peer.get("out") == number(-1)

        await peer.put("nil", None)
        async with await cache.key_view(Filters.always()) as all_keys:
            mapped = await all_keys.get_from_source("nil")
            assert mapped is not None and mapped.key == "nil" and mapped.value is None
            assert await all_keys.get_from_source("absent") is None
            cache._events_manager._disconnect()
            await peer.put("missed", number(42))
            await cache._events_manager._reconnect()
            await all_keys.wait_ready()
            fresh = await all_keys.get_from_source("missed")
            assert fresh is not None and fresh.value == number(42)
        print(f"verified view source on v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
        await peer.release()
