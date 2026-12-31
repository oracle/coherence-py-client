# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Source reads use the frozen predicate independently of the published image."""

import asyncio
from types import MethodType
from typing import Any
from unittest.mock import AsyncMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Aggregators, Extractors, Filters, ViewCapacityError, pof, request_timeout
from coherence.client import NamedCacheClient
from coherence.event import MapLifecycleEvent
from coherence.filter import _ViewKeys
from tests.unit import test_view as full_tests
from tests.unit import test_view_changes as change_tests
from tests.unit.test_aggregate_results import response
from tests.unit.test_view import Source

source = change_tests.source
json_source = full_tests.source
pytestmark = pytest.mark.asyncio


async def test_unreported_changes_bypass_both_local_images(source: Source) -> None:
    view = await change_tests.ready(source, "old")
    cache = source.cache
    query = asyncio.create_task(view.get_all_from_source(iter(["b", "omitted", "a", "b"])))
    await source.query()
    assert source.rows.filters[-1] == source.rows.serializer.serialize_control(
        Filters.for_keys(Filters.always(), ["b", "omitted", "a"]), query=True
    )
    source.row("a", ["new"])
    source.row("b", None)
    source.rows.finish()
    result = await query
    assert [(e.key, e.value) for e in result] == [("b", None), ("a", ["new"])]
    assert await view.get("a") == "old" and not await view.contains_key("b")
    assert view.metrics.pending_bytes == 0
    assert await view.get_all_from_source([]) == ()
    with pytest.raises(TypeError):
        await view.get_all_from_source(None)  # type: ignore[arg-type]
    assert len(source.rows.filters) == 2
    cache.get.assert_not_called()
    cache.get_all.assert_not_called()
    cache._near_cache.get.assert_not_called()
    await source.close_view(view)


@pytest.mark.parametrize("failure", ["duplicate", "wrong", "terminal"])
async def test_failed_last_chunk_discards_all(source: Source, failure: str) -> None:
    view = await change_tests.ready(source, "old")
    keys = [str(i) for i in range(257)]
    read = asyncio.create_task(view.get_all_from_source(keys))
    await source.query()
    source.row("0", "early")
    source.rows.finish()
    await source.query()
    assert not read.done()
    source.row("256", "late")
    if failure == "terminal":
        source.rows.finish(ValueError("failure"))
    else:
        source.row("256" if failure == "duplicate" else "0", "bad")
        if source.rows.version == 0:
            source.rows.finish()
        else:
            # Reply validation retires this request before a late Complete.
            assert not source.rows.observers
    with pytest.raises(ValueError, match="Duplicate|Unexpected|failure"):
        await read
    assert len(source.rows.filters) == 3 and not source.rows.observers
    assert await view.get("a") == "old" and view.metrics.resync_count == 0
    await source.close_view(view)


async def test_one_fallback_scan_and_no_aggregate_widening(source: Source) -> None:
    native = source.rows.serializer.format == "pof"
    target = pof.UserType(10001, 0, ((0, "west"), (1, pof.Int64(42)))) if native else 2**53 + 1
    view = await change_tests.ready(source, "old")
    keys: list[Any] = [str(n) for n in range(256)] + [target]
    query = asyncio.create_task(view.get_all_from_source(keys))
    await source.query()
    source.row("other" if native else 2**53, "unrequested")
    source.row(target, "match")
    source.rows.finish()
    assert [e.value for e in await query] == ["match"]
    assert source.rows.filters == [source.rows.filters[0]] * 2
    with pytest.raises(ValueError, match="Cannot restrict"):
        await view.aggregate_from_source(Aggregators.count(), keys=keys)
    source.cache.aggregate.assert_not_called()
    await source.close_view(view)


async def test_aggregate_combines_all_keys_in_one_operation(source: Source) -> None:
    view = await change_tests.ready(source, "old")
    aggregate = source.cache.aggregate = AsyncMock(return_value=42)
    keys = [str(i) for i in range(257)]
    count = Aggregators.count()
    assert await view.aggregate_from_source(count, keys=[*keys, keys[0]]) == 42
    aggregate.assert_awaited_once()
    assert aggregate.await_args is not None
    scope = aggregate.await_args.kwargs["filter"]
    assert isinstance(scope, _ViewKeys) and scope.predicate.keys == keys
    assert scope.frames == tuple(map(source.rows.serializer.serialize_key, keys))
    with pytest.raises(ValueError):
        await view.aggregate_from_source(count, keys=[], filter=Filters.always())
    with pytest.raises(ValueError):
        await view.entries_from_source(Filters.for_keys(Filters.always(), []))
    aggregate.assert_awaited_once()
    await source.close_view(view)


async def test_reducer_checks_selected_frames(source: Source) -> None:
    view = await change_tests.ready(source, "old")
    codec = source.rows.serializer
    native = codec.format == "pof"
    frame = bytes.fromhex("15550241015b014e016264") if native else b'\x15[1,{"entries":[{"key":"b"}]}]'
    agent = Aggregators.count().and_then(Aggregators.priority(Aggregators.reduce(Extractors.identity())))
    cache = source.cache
    if source.rows.version:

        async def aggregate(agent: Any, *, filter: Any) -> None:
            call = cache._request_factory.aggregate_request(agent, filter=filter)
            call._next(response(frame))

        cache.aggregate = aggregate
    else:
        cache._serializer = codec
        cache._client_stub.aggregate = AsyncMock(return_value=BytesValue(value=frame))
        cache.aggregate = MethodType(NamedCacheClient.aggregate, cache)
    for keys in (["a"], []):
        with pytest.raises(ValueError, match="Unexpected reducer key"):
            await view.aggregate_from_source(agent, keys=keys)
        if native:
            with pytest.raises(pof.UnsupportedType, match="Explicit key sets"):
                await view.aggregate_from_source(Aggregators.record(), keys=keys)
    assert view.ready
    await source.close_view(view)


@pytest.mark.parametrize("operation", ["close", "withdraw", "timeout", "cancel"])
async def test_retire_pending_read(source: Source, operation: str) -> None:
    view = await change_tests.ready(source, "old")
    async with request_timeout(0.1 if operation == "timeout" else 3):
        task = asyncio.create_task(view.entries_from_source())
        await source.query()
        source.row("a", "new")
        if operation == "close":
            await source.close_view(view)
            with pytest.raises(RuntimeError, match="closed"):
                await task
        elif operation == "withdraw":
            source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
            with pytest.raises(ConnectionError):
                await task
            await source.query()
            source.row("b", "fresh")
            source.rows.finish()
            await view.wait_ready()
            assert await view.get("b") == "fresh"
        elif operation == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(TimeoutError):
                await task
    assert not view._source_reads
    if operation != "close":
        await source.close_view(view)


async def test_late_result_after_withdrawal(source: Source) -> None:
    view = await change_tests.ready(source, "initial")
    dispatched = asyncio.Event()

    async def aggregate(*args: Any, **kwargs: Any) -> int:
        dispatched.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            return 42
        raise AssertionError

    source.cache.aggregate = aggregate
    read = asyncio.create_task(view.aggregate_from_source(Aggregators.count()))
    await dispatched.wait()
    source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
    await source.query()
    source.row("a", "later")
    source.rows.finish()
    await view.wait_ready()
    with pytest.raises(ConnectionError):
        await read
    await source.close_view(view)


async def test_selection_and_result_budgets_are_separate_from_view(source: Source) -> None:
    view = await change_tests.ready(source, "ok", max_bytes=32, max_entries=1)
    with pytest.raises(ViewCapacityError):
        await view.get_all_from_source(["a", "b"])
    query = asyncio.create_task(view.get_from_source("large"))
    await source.query()
    source.row("large", "x" * 100)
    source.rows.finish()
    with pytest.raises(ViewCapacityError):
        await query
    assert await view.get("a") == "ok" and not view.metrics.pending_bytes
    await source.close_view(view)


async def test_reject_invalid_json_keys_on_input_and_output(json_source: Source) -> None:
    view = await json_source.ready()
    for bad in [float("inf"), float("nan"), "\udc00"]:
        with pytest.raises(ValueError):
            await view.get_all_from_source(["a", bad])
    assert len(json_source.rows.filters) == 1
    read = asyncio.create_task(view.entries_from_source())
    await json_source.query()
    json_source.row(float("inf"), "unexpected")
    json_source.rows.finish()
    with pytest.raises(ValueError):
        await read
    assert view.ready
    await json_source.close_view(view)
