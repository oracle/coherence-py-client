# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Validate real processor arrays, skipped conditions and omitted bulk results."""

from typing import Any
from uuid import uuid4

from coherence import Filters
from coherence import Processors as P
from coherence import Session, pof


async def composite_results(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-composite-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    value = pof.Int32(7) if session.format == "pof" else 7
    try:
        await observer.put("a", value)
        pair = P.nop().and_then(P.extract())
        skipped = pair.when(Filters.never())
        action = P.priority(P.nop().and_then(pair).and_then(skipped))
        expected = [True, [True, value], None]
        assert await cache.invoke("a", action) == expected
        assert await cache.invoke("a", skipped) is None
        rows = await cache.invoke_all(action, keys={"a"})
        assert [(row.key, row.value) async for row in rows] == [("a", expected)]
        rows = await cache.invoke_all(skipped, keys={"a"})
        assert [row async for row in rows] == []
        assert await observer.get("a") == value
        print(f"verified composite results v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
