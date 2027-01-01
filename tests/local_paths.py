# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Local boolean and nested-field selection over independently maintained rows."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors as X
from coherence import Filters as F
from coherence import Session, ViewChangeKind, pof


async def local_paths(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-local-paths-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    writer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    try:
        for key, active, rank, text in [
            ("a", True, 1, "\U00010000"),
            ("b", True, 1, "\U00010000"),
            ("c", False, 2, "\ue000"),
        ]:
            await writer.put(key, {"child": {"active": active, "rank": number(rank), "name": text}})
        await writer.put("d", None)
        async with await cache.view(F.always()) as view:
            active = F.equals("child.active", True)
            rows = await view.select_local(active, order_by=X.extract("child.name"), reverse=True)
            assert [row.key for row in rows] == ["a", "b"]
            rows[0].value["child"]["active"] = False
            assert (await view.get("a"))["child"]["active"] is True
            assert [r.key for r in await view.select_local(order_by=X.extract("child.active"))] == ["d", "c", "a", "b"]
            assert [r.key for r in await view.select_local(order_by=X.extract("child.name"))] == ["d", "a", "b", "c"]
            assert {r.key for r in await view.select_local(F.between("child.rank", number(1), number(1)))} == {"a", "b"}
            assert [r.key for r in await view.select_local(F.is_none("child.active"))] == ["d"]
            async with await view.index_by(lambda value: None if value is None else value["child"]["active"]) as index:
                assert set(await index.keys(True)) == {"a", "b"}
                async with asyncio.timeout(8), view.changes() as changes:
                    for _ in range(4):
                        assert (await anext(changes)).kind == ViewChangeKind.INSERT
                    assert (await anext(changes)).kind == ViewChangeKind.SYNCHRONIZED
                    await writer.put("a", {"child": {"active": False, "rank": number(3), "name": "z"}})
                    changed = await anext(changes)
                    assert changed.kind == ViewChangeKind.UPDATE and changed.key == "a"
                    assert [r.key for r in await view.select_local(active)] == ["b"]
                    assert await index.keys(True) == ("b",)
            assert (await view.lookup("d")).value is None and await view.lookup("absent") is None
        print(f"verified local paths v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
        await writer.release()
