# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""One-shot reconciliation stages every batch under one deadline."""

import asyncio
from typing import Any

import pytest

from coherence import Filters, request_timeout
from coherence.client import NamedMap
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_repair import Transport


@pytest.fixture(params=[(v, f) for v in (0, 1) for f in ("json", "pof")])
def transport(request: pytest.FixtureRequest) -> Transport:
    version, fmt = request.param
    return Transport(version, JSONSerializer() if fmt == "json" else PofSerializer())


async def begin(w: Transport, keys: Any, **options: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(NamedMap.reconcile(w.cache, keys, max_entries=1000, max_bytes=100_000, **options))
    await asyncio.wait_for(w.sent.wait(), 1)
    w.sent.clear()
    return task


@pytest.mark.asyncio
async def test_order_null_omissions_and_detachment(transport: Transport) -> None:
    w = transport
    keys = ["b", "missing", "a", "b"]
    task = await begin(w, iter(keys))
    keys[:] = ["other"]
    encode = w.serializer.serialize
    w.row(encode("a"), encode(["owned"]))
    w.row(encode("b"), encode(None))
    w.finish()
    result = await task
    assert [(r.key, r.value) for r in result] == [("b", None), ("a", ["owned"])]
    result[1].value.append("mutated")
    w.cache.get_all.assert_not_called()
    w.cache._near_cache.get.assert_not_called()
    assert not w.observers
    assert await NamedMap.reconcile(w.cache, [], max_entries=1, max_bytes=10) == ()
    assert len(w.filters) == 1


@pytest.mark.asyncio
async def test_last_chunk_failure_discards_prefix(transport: Transport) -> None:
    w = transport
    task = await begin(w, (str(n) for n in range(257)))
    encode = w.serializer.serialize
    w.row(encode("0"), encode("early"))
    w.finish()
    await asyncio.wait_for(w.sent.wait(), 1)
    w.row(encode("256"), encode("late"))
    w.finish(ConnectionError("last chunk"))
    with pytest.raises(ConnectionError, match="last chunk"):
        await task
    assert len(w.filters) == 2 and not w.observers
    w.cache.get_all.assert_not_called()


@pytest.mark.asyncio
async def test_shared_deadline_and_limits(transport: Transport) -> None:
    w = transport
    for limits in ((True, 10), (0, 10), (1, -1), (1, 0)):
        with pytest.raises(ValueError):
            await NamedMap.reconcile(w.cache, [], max_entries=limits[0], max_bytes=limits[1])
    with pytest.raises(TypeError):
        await NamedMap.reconcile(w.cache, None, max_entries=1, max_bytes=10)
    with pytest.raises(BufferError):
        await NamedMap.reconcile(w.cache, ["a", "b"], max_entries=1, max_bytes=100)
    with pytest.raises(BufferError):
        await NamedMap.reconcile(w.cache, ["too long"], max_entries=1, max_bytes=1)
    assert not w.filters
    async with request_timeout(0.03):
        task = await begin(w, ["a"])
        with pytest.raises(TimeoutError):
            await task
    assert len(w.filters) == 1 and not w.observers


@pytest.mark.asyncio
async def test_fallback_once_and_result_budget(transport: Transport) -> None:
    w = transport
    # UserType is opaque in POF. An oversized JSON integer cannot be represented
    # safely in the Java collection used by the restricted filter.
    from coherence import pof

    key = pof.UserType(10001, 0, ((0, "west"),)) if w.serializer.format == "pof" else 2**53 + 1
    task = await begin(w, [key], predicate=Filters.always())
    encode = w.serializer.serialize
    w.row(encode("unrequested"), encode(None))
    w.row(encode(key), encode(None))
    w.finish()
    result = await task
    assert len(result) == 1 and result[0].key == key and result[0].value is None
    assert len(w.filters) == 1
    w.sent.clear()
    task = asyncio.create_task(NamedMap.reconcile(w.cache, ["a"], max_entries=1, max_bytes=8))
    await asyncio.wait_for(w.sent.wait(), 1)
    w.row(encode("a"), encode("larger than the budget"))
    with pytest.raises(BufferError):
        await task
    assert not w.observers
