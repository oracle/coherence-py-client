# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Extractors, Filters, NamedMap, pof
from coherence.client import NamedCacheClient
from coherence.comparator import SafeComparator
from coherence.filter import _PageFilter
from coherence.serialization import PofSerializer
from tests.unit.test_query_close import Call, client, codec
from tests.unit.test_streaming import Handler, row, stream


@pytest.mark.parametrize("size", [True, False, 0, -1, 2**31, 1.5])
@pytest.mark.asyncio
async def test_invalid_size_before_query(size: Any) -> None:
    cache = MagicMock()
    with pytest.raises(ValueError):
        await NamedMap.entry_pages(cache, size)
    cache.entries.assert_not_called()
    with pytest.raises(ValueError):
        NamedMap.key_pager(cache, size)


def test_pager_requires_a_backing_predicate() -> None:
    cache = MagicMock()
    associated = Filters.always().associated_with("x")
    bad_order: Any = "bad"
    with pytest.raises(ValueError):
        NamedMap.key_pager(cache, 1, associated)
    with pytest.raises(ValueError):
        NamedMap.key_pager(cache, 1, Filters.always().in_partitions(257, []))
    with pytest.raises(TypeError):
        NamedMap.value_pager(cache, 1, comparator=bad_order)


@pytest.mark.parametrize(
    "page,ordered,expected",
    [
        (0, False, "158e0100008601000034004001410040016b03640464056440"),
        (1, False, "158e0100008601000034004001410040016b026a03640464056440"),
        (1, True, "158e0100008601000034004001410040016b026a032b0000640161400464056440"),
    ],
)
def test_java_limit_filter(page: int, ordered: bool, expected: str) -> None:
    # Java controls shared with coherence-go-client #249.
    predicate = Filters.greater(Extractors.identity(), pof.Int32(0))
    limit = _PageFilter(predicate, 2, page, SafeComparator() if ordered else None)
    serializer = PofSerializer()
    assert serializer.serialize_control(limit, query=True).hex() == expected
    nested = limit.And(Filters.always())
    for fmt in (codec, serializer):
        with pytest.raises(ValueError):
            fmt.serialize_control(limit)
        with pytest.raises(ValueError):
            fmt.serialize_control(nested, query=True)


def value(x: Any) -> BytesValue:
    return BytesValue(value=codec.serialize(x))


def source(*calls: Call) -> tuple[Any, Any]:
    cache, rpc = client("values", False, *calls)
    cache.values = NamedCacheClient.values.__get__(cache)
    return cache, rpc


@pytest.mark.asyncio
async def test_one_stream_preserves_short_batch_before_terminal() -> None:
    error = ValueError("failure")
    cache, rpc = source(Call(value(None), value(1), value(1), error))
    batches = await NamedMap.value_pages(cache, 2, Filters.always())
    first = await anext(batches)
    assert await anext(batches) == [1]
    assert first == [None, 1]
    with pytest.raises(ValueError) as exc:
        await anext(batches)
    assert exc.value is error
    assert [b async for b in batches] == []
    rpc.assert_called_once()


@pytest.mark.asyncio
async def test_v1_batches_preserve_terminal_and_drop_partial_on_timeout() -> None:
    for error in (ValueError("server"), TimeoutError()):
        cache = MagicMock()
        rows = stream()
        handler = Handler()
        await rows.dispatch(handler)
        cache.keys = AsyncMock(return_value=rows)
        batches = await NamedMap.key_pages(cache, 3)
        rows._next(row(42))
        rows._err(error)
        if not isinstance(error, TimeoutError):
            assert await anext(batches) == [42]
        with pytest.raises(type(error)) as exc:
            await anext(batches)
        assert exc.value is error
        assert not handler.observers
        cache.keys.assert_awaited_once()


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.asyncio
async def test_pending_batch_discarded(cancel: bool) -> None:
    call = Call(value(1), "hold", value(2), late=True)
    cache, rpc = source(call)
    batches = await NamedMap.value_pages(cache, 2)
    task = asyncio.ensure_future(anext(batches))
    await asyncio.wait_for(call.started.wait(), 1)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await batches.aclose()
        with pytest.raises(StopAsyncIteration):
            await task
    await batches.aclose()
    assert call.cancellations == 1
    rpc.assert_called_once()


@pytest.mark.asyncio
async def test_server_page_cursor_and_frozen_query() -> None:
    held = Call(value(1), "hold")
    cache, rpc = source(
        held,
        Call(value(1), ValueError("terminal")),
        Call(value(1), value(1)),
        Call(value(2), value(3), value(4)),
        Call(value(None)),
        Call(value(1)),
    )
    predicate: Any = Filters.greater(Extractors.identity(), 0)
    order = SafeComparator()
    pager = NamedMap.value_pager(cache, 2, predicate, order)
    order.nullFirst = False
    predicate.value = 999
    with pytest.raises(ValueError):
        await pager.previous()
    with pytest.raises(ValueError):
        await pager.page(True)
    with pytest.raises(ValueError):
        await pager.page(2**30 - 1)
    rpc.assert_not_called()
    task = asyncio.create_task(pager.next())
    await asyncio.wait_for(held.started.wait(), 1)
    with pytest.raises(RuntimeError):
        await pager.page(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert held.cancellations == 1
    with pytest.raises(ValueError, match="terminal"):
        await pager.next()
    assert await pager.next() == [1, 1]
    with pytest.raises(ValueError):
        await pager.previous()
    with pytest.raises(ValueError, match="exceeded"):
        await pager.page(7)
    assert await pager.next() == [None]
    assert await pager.next() == []
    assert await pager.previous() == [1]
    requests = [c.args[0] for c in rpc.call_args_list]
    assert [json.loads(r.filter[1:])["page"] for r in requests] == [0, 0, 0, 7, 1, 0]
    for r in requests:
        payload = json.loads(r.filter[1:])
        assert payload["@class"] == "util.filter.LimitFilter"
        assert payload["filter"]["value"] == 0
        assert payload["comparator"] == json.loads(r.comparator[1:])
        assert payload["comparator"]["nullFirst"] is True
