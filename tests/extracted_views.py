# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Server-side extraction with an independent source writer and a real listener stream."""

import asyncio
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewChangeKind, ViewStatus, pof
from tests.pof_types import NewAccount


async def extracted_views(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-extracted-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    portable = session.format == "pof"
    threshold = 2**32
    predicate = Filters.greater("balance", pof.Int64(threshold) if portable else threshold)
    manager = cache._events_manager

    async def put(key: str, owner: str | None, delta: int) -> None:
        balance = threshold + delta
        row: Any = (
            NewAccount("EUR", balance, owner)
            if portable
            else {
                "@class": "account",
                "owner": owner,
                "balance": balance,
                "currency": "EUR",
            }
        )
        await peer.put(key, row)

    async def check(**expected: str | None) -> None:
        assert {k async for k in await peer.keys(predicate)} == set(expected)
        async with asyncio.timeout(6):
            while True:
                await view.wait_ready()
                if not view.metrics.pending_keys and {e.key: e.value for e in await view.snapshot()} == expected:
                    break
                await asyncio.sleep(0.01)

    try:
        await put("a", "Ada", 1)
        await put("b", "Bob", -1)
        await put("n", None, 2)
        with patch.object(cache, "_view_entries", side_effect=AssertionError("source scan")):
            async with asyncio.timeout(30), await cache.extracted_view(predicate, Extractors.extract("owner")) as view:
                assert [g.options[0] for g in manager._filter_map.values()] == [True, False]
                await check(a="Ada", n=None)
                assert await view.contains_key("n") and await view.get("n") is None
                async with await view.index() as index:
                    assert await index.keys(None) == ("n",)
                    selected = await view.select(order_by=lambda k, v: v or "")
                    assert [entry.key for entry in selected] == ["n", "a"]
                    async with view.changes(match=lambda k, v: v == "Anna", max_pending=1) as changes:
                        assert (await anext(changes)).kind == ViewChangeKind.SYNCHRONIZED
                        await put("a", "Anna", 2)
                        entered = await anext(changes)
                        assert entered.kind == ViewChangeKind.INSERT and entered.new == "Anna"
                    await check(a="Anna", n=None)
                    await put("n", "Eve", 3)
                    await check(a="Anna", n="Eve")
                    await put("b", "Bea", 1)
                    await check(a="Anna", b="Bea", n="Eve")
                    await put("a", "Anna", -1)
                    await check(b="Bea", n="Eve")
                    await put("n", None, 4)
                    await check(b="Bea", n=None)
                    assert await index.keys("Bea") == ("b",)
                    assert view.metrics.resync_count == 0
                    manager._disconnect()
                    assert view.status == ViewStatus.RECOVERING and index.closed
                    await put("b", "Zoe", 3)
                    await manager._reconnect()
                    await check(b="Zoe", n=None)
                await peer.remove("b")
                await check(n=None)
                assert view.metrics.resync_count == 1
        assert not manager._filter_map
        await peer.clear()
        await peer.put("k", "exact")
        async with await cache.extracted_view(Filters.always(), Extractors.identity()) as identity:
            assert await identity.get("k") == "exact"
    finally:
        await cache.release()
        await peer.release()
    print(f"verified extracted view on v{session._protocol_version} {session.format} to {service}")
