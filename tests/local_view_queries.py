# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise local reads and index intersections over committed, peer-populated views."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors as X
from coherence import Filters as F
from coherence import Session, ViewChangeKind, pof


async def local_view_queries(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-local-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    writer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    try:
        for key, item in [("a", 1), ("b", 1), ("c", 2), ("d", 3), ("e", 0)]:
            await writer.put(key, number(item))
        predicate = F.greater(X.identity(), number(0))
        async with (
            await cache.view(predicate) as full,
            await cache.projected_view(predicate, lambda n: None if n == number(3) else n) as projected,
            await full.index() as by_value,
            await full.index_by(lambda n: "low" if n == number(1) else "other", java_strings=True) as by_group,
        ):
            assert [r.key for r in await full.get_all(["c", "e", "none", "b", "c"])] == ["c", "b"]
            assert (await projected.lookup("d")).value is None and await projected.lookup("e") is None
            assert [r.key for r in await projected.select_local(order_by=X.identity())] == ["d", "a", "b", "c"]
            selected = F.greater_equals(X.key(), "b").And(F.less(X.identity(), number(3)))
            assert [r.key for r in await full.select_local(selected, order_by=X.identity(), reverse=True)] == ["c", "b"]
            low = by_group.between("low", "low")
            ranks = by_value.between(number(1), number(2))
            assert [r.key for r in await full.select_indexed(ranks, low)] == ["a", "b"]
            async with (
                asyncio.timeout(8),
                full.changes(
                    match=lambda k, v: k == "a", staging_pending=6, staging_bytes=512, max_pending=2
                ) as changes,
            ):
                assert (await anext(changes)).kind == ViewChangeKind.INSERT
                assert (await anext(changes)).kind == ViewChangeKind.SYNCHRONIZED
                await writer.put("a", number(2))
                assert (await anext(changes)).new == number(2)
                assert [r.key for r in await full.select_indexed(ranks, low)] == ["b"]
                assert (await full.lookup("a")).value == await writer.get("a") == number(2)
        print(f"verified local view queries v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
        await writer.release()
