# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare local selections and range results with an independent source query."""

import asyncio
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewIndex, pof


async def view_selection(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-selection-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    portable = session.format == "pof"
    number = pof.Int32 if portable else int
    first, second = (pof.Int32(1), pof.Int64(1)) if portable else (True, 1)
    predicate = Filters.greater(Extractors.identity(), number(0))
    frame = session._serializer.serialize_key

    def scalar(value: Any) -> int:
        return value.value if portable else value

    def project(value: Any) -> Any:
        n = scalar(value)
        if n == 40:
            return None
        # Equal numeric ranks from two different POF types.
        return pof.Int64(2) if portable and n == 21 else number(n // 10)

    async def compare(index: ViewIndex[Any, Any]) -> None:
        remote = {frame(e.key): e.value async for e in await peer.entries(predicate)}
        expected = {k: project(v) for k, v in remote.items()}
        async with asyncio.timeout(6):
            while True:
                if (
                    not any(v.metrics.pending_keys for v in (full, keys, projected))
                    and {frame(e.key): e.value for e in await full.snapshot()} == remote
                    and set(map(frame, await keys.snapshot())) == set(remote)
                    and {frame(e.key): e.value for e in await projected.snapshot()} == expected
                ):
                    break
                await asyncio.sleep(0.01)
        with ExitStack() as stack:
            for method in ("get", "keys", "entries", "_view_entries", "_view_key_frames", "add_index"):
                stack.enter_context(patch.object(cache, method, side_effect=AssertionError(method)))
            selected = await full.select(lambda k, v: scalar(v) >= 20)
            assert {frame(e.key) for e in selected} == {k for k, v in remote.items() if scalar(v) >= 20}
            assert set(map(frame, await keys.select(lambda k: not isinstance(k, str)))) == {frame(first), frame(second)}
            assert {frame(e.key) for e in await projected.select(lambda k, v: v is None)} == set(
                map(frame, await index.keys(None))
            )
            ordered = [frame(k) for k in await index.range_keys()]
            assert set(ordered) == {k for k, v in expected.items() if v is not None}
            assert [scalar(expected[k]) for k in ordered] == sorted(
                scalar(v) for v in expected.values() if v is not None
            )
            for lower in (False, True):
                for upper in (False, True):
                    chosen = await index.range_keys(number(2), number(3), include_lower=lower, include_upper=upper)
                    matches = {
                        k
                        for k, v in expected.items()
                        if v is not None and ((lower and scalar(v) == 2) or (upper and scalar(v) == 3))
                    }
                    assert sorted(map(frame, chosen)) == sorted(matches)

    try:
        for key, value in ((first, 20), (second, 21), ("low", 10), ("high", 30), ("null", 40), ("out", 0)):
            await peer.put(key, number(value))
        async with (
            asyncio.timeout(32),
            await cache.view(predicate) as full,
            await cache.key_view(predicate) as keys,
            await cache.projected_view(predicate, project) as projected,
            await projected.index() as index,
        ):
            await compare(index)
            if portable:
                assert await index.keys(pof.Int32(2)) == (first,)
                assert await index.keys(pof.Int64(2)) == (second,)
            await peer.put(first, number(30))
            await peer.remove("low")
            await compare(index)
            cache._events_manager._disconnect()
            assert index.closed
            await peer.put("out", number(20))
            await cache._events_manager._reconnect()
            for view in (full, keys, projected):
                await view.wait_ready()
            async with await projected.index() as fresh:
                assert fresh.generation > index.generation
                await compare(fresh)
    finally:
        await cache.release()
        await peer.release()
    print(f"verified view selection on v{session._protocol_version} {session.format} to {service}")
