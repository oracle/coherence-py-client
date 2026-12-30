# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare local selections and range results with an independent source query."""

import asyncio
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewChangeKind, ViewIndex, pof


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

    async def compare(
        index: ViewIndex[Any, Any], whole: ViewIndex[Any, Any], tens: ViewIndex[Any, Any], digits: ViewIndex[Any, Any]
    ) -> None:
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
            assert whole.resident_bytes == full.metrics.resident_bytes
            assert [frame(k) for k in await whole.range_keys()] == sorted(remote, key=lambda k: (scalar(remote[k]), k))
            for value in (number(20), number(30)):
                assert sorted(map(frame, await whole.keys(value))) == sorted(k for k, v in remote.items() if v == value)
            assert sorted(map(frame, await tens.keys(None))) == sorted(k for k, v in expected.items() if v is None)
            assert sorted(map(frame, await digits.keys("0"))) == sorted(
                k for k, v in remote.items() if scalar(v) % 10 == 0
            )
            assert [frame(k) for k in await digits.range_keys()] == sorted(
                remote, key=lambda k: (scalar(remote[k]) % 10, k)
            )
            selected = await full.select(lambda k, v: scalar(v) >= 20)
            assert {frame(e.key) for e in selected} == {k for k, v in remote.items() if scalar(v) >= 20}
            assert set(map(frame, await keys.select(lambda k: not isinstance(k, str)))) == {frame(first), frame(second)}
            assert {frame(e.key) for e in await projected.select(lambda k, v: v is None)} == set(
                map(frame, await index.keys(None))
            )
            by_value = await full.select(order_by=lambda k, v: scalar(v), reverse=True)
            assert [frame(e.key) for e in by_value] == sorted(remote, key=lambda k: (-scalar(remote[k]), k))
            by_key = await keys.select(order_by=frame)
            assert list(map(frame, by_key)) == sorted(remote)
            by_rank = await projected.select(lambda k, v: v is not None, order_by=lambda k, v: scalar(v))
            ranked = [k for k, value in expected.items() if value is not None]
            order = sorted(ranked, key=lambda k: (scalar(expected[k]), k))
            assert [frame(e.key) for e in by_rank] == order
            assert [frame(k) for k in await tens.range_keys()] == order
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
            await full.index() as whole,
            await full.index_by(project) as tens,
            await full.index_by(lambda v: str(scalar(v) % 10)) as digits,
        ):
            await compare(index, whole, tens, digits)
            if portable:
                assert await index.keys(pof.Int32(2)) == (first,)
                assert await index.keys(pof.Int64(2)) == (second,)
            kind = ViewChangeKind
            async with (
                full.changes(key=second, max_pending=2) as exact,
                keys.changes(match=lambda k: k == "low", max_pending=2) as membership,
                projected.changes(match=lambda k, v: v is None, max_pending=2) as nulls,
            ):
                assert frame((await anext(exact)).key) == frame(second)
                assert (await anext(membership)).key == "low"
                assert (await anext(nulls)).key == "null"
                for stream in (exact, membership, nulls):
                    assert (await anext(stream)).kind == kind.SYNCHRONIZED
                await peer.put(first, number(40))
                entered = await anext(nulls)
                assert entered.kind == kind.INSERT and frame(entered.key) == frame(first) and entered.new is None
                await peer.put(first, number(30))
                left = await anext(nulls)
                assert left.kind == kind.DELETE and frame(left.key) == frame(first) and left.old is None
                await peer.remove("low")
                assert (await anext(membership)).kind == kind.DELETE
                await peer.put(second, number(22))
                update = await anext(exact)
                assert frame(update.key) == frame(second) and update.new == number(22)
                await compare(index, whole, tens, digits)
            cache._events_manager._disconnect()
            assert all(idx.closed for idx in (index, whole, tens, digits))
            await peer.put("out", number(20))
            await cache._events_manager._reconnect()
            for view in (full, keys, projected):
                await view.wait_ready()
            async with (
                await projected.index() as fresh,
                await full.index() as values,
                await full.index_by(project) as scores,
                await full.index_by(lambda v: str(scalar(v) % 10)) as ones,
            ):
                assert fresh.generation > index.generation and values.generation > whole.generation
                await compare(fresh, values, scores, ones)
    finally:
        await cache.release()
        await peer.release()
    print(f"verified source indexes on v{session._protocol_version} {session.format} to {service}")
    print(f"verified selected changes on v{session._protocol_version} {session.format} to {service}")
    print(f"verified view selection on v{session._protocol_version} {session.format} to {service}")
