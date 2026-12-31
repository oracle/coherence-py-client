# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""One-shot source reconciliation preserves order and nulls without using the front."""

from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, pof
from tests.near_invalidation import front


async def reconcile_rows(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-reconcile-{uuid4().hex}"
    cache: Any = await front(session, name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    try:
        await observer.put("a", number(7))
        await observer.put("null", None)
        await observer.put("256", number(31))
        assert await cache.get("a") == number(7)
        await observer.put("a", number(9))
        stats = cache.near_cache_stats
        before = stats.hits, stats.misses
        groups = len(cache._events_manager._filter_map)
        rows = await cache.reconcile(["null", "missing", "a", "null"], max_entries=10, max_bytes=1024)
        assert [(r.key, r.value) for r in rows] == [("null", None), ("a", number(9))]
        selected = await cache.reconcile(
            ["a", "256", "null"], Filters.greater(Extractors.identity(), number(10)), max_entries=10, max_bytes=1024
        )
        assert [(r.key, r.value) for r in selected] == [("256", number(31))]
        rows = await cache.reconcile([str(n) for n in range(257)], max_entries=300, max_bytes=10000)
        assert [(r.key, r.value) for r in rows] == [("256", number(31))]
        assert await cache.reconcile([], max_entries=1, max_bytes=1) == ()
        assert (stats.hits, stats.misses) == before and len(cache._events_manager._filter_map) == groups
        assert await observer.get("a") == number(9) and await observer.contains_key("null")
        print(f"verified reconciliation v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
