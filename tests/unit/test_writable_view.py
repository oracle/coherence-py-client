# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Guarded server writes are independent of local image lag and are never replayed."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from coherence import (
    CacheView,
    Extractors,
    Filters,
    KeyView,
    NamedMap,
    Processors,
    ProjectedView,
    ViewStatus,
    WritableView,
)
from coherence.filter import EqualsFilter, Filter
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_view import Source

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=[(v, codec) for v in (0, 1) for codec in (JSONSerializer, PofSerializer)])
async def source(request: pytest.FixtureRequest) -> AsyncIterator[Source]:
    version, codec = request.param
    src = Source(version, codec())
    src.cache.invoke = AsyncMock()
    try:
        if not version:
            await src.events.change(src.manager._ensure_stream())
        yield src
        src.check_idle()
    finally:
        await src.events.close()


async def open_view(src: Source, predicate: Filter) -> WritableView[Any, Any]:
    opening = asyncio.create_task(NamedMap.writable_view(src.cache, predicate))
    await src.subscribe()
    src.rows.finish()
    return await opening


async def test_one_atomic_request_frozen_guard_and_no_local_prediction(source: Source) -> None:
    original = EqualsFilter(Extractors.key(), "a")
    view = await open_view(source, original)
    original.value = "b"
    codec = source.rows.serializer
    invoke = source.cache.invoke
    invoke.side_effect = [[True, None], [None, None], [True, None], [None, None]]
    assert await view.put("a", None)
    assert not await view.put("b", False)
    assert not await view.contains_key("a")  # No event has arrived.
    assert await view.remove("a")  # Decide at the source even if the image lags.
    assert not await view.remove("a")
    assert invoke.await_count == 4
    assert view.metrics.resync_count == 0
    predicate = Filters.equals(Extractors.key(), "a")
    present = Filters.present().And(predicate)
    for call, key, guard, action in zip(
        invoke.await_args_list,
        ["a", "b", "a", "a"],
        [predicate, predicate, present, present],
        [
            Processors.conditional_put(predicate, None),
            Processors.conditional_put(predicate, False),
            Processors.conditional_remove(present),
            Processors.conditional_remove(present),
        ],
        strict=True,
    ):
        expected = Processors.nop().when(guard).and_then(action)
        assert call.args[0] == key
        assert codec.serialize_control(call.args[1]) == codec.serialize_control(expected)
    await source.close_view(view)
    with pytest.raises(RuntimeError):
        await view.remove("a")
    assert invoke.await_count == 4


async def test_only_stable_key_predicates(source: Source) -> None:
    key = Filters.equals(Extractors.key("tenant"), "west")
    bad = Filters.equals("tenant", "west")
    for rejected in (Filters.present(), bad, key.Or(bad), Filters.negate(bad), Filters.all([key, bad])):
        with pytest.raises(ValueError, match="key-only"):
            await NamedMap.writable_view(source.cache, rejected)
    assert not source.ids
    assert not source.rows.filters
    for kind in (CacheView, KeyView, ProjectedView):
        assert not hasattr(kind, "put")
        assert not hasattr(kind, "remove")
    valid = Filters.negate(Filters.never()).And(key.Or(Filters.always()))
    view = await open_view(source, valid)
    await source.close_view(view)


async def test_invalid_decisions_require_fresh_image(source: Source) -> None:
    view = await open_view(source, Filters.always())
    # More immediate failures than the retry limit. Each confirmed reload
    # must reset the budget even when a new call beats the worker to the loop.
    for i, reply in enumerate([None, False, [], [True], [1, None], [False, None], [True, False], [None, None, None]]):
        source.cache.invoke.return_value = reply
        with pytest.raises(ValueError, match="decision"):
            await view.put("a", "new")
        assert view.status == ViewStatus.RECOVERING
        with pytest.raises(ConnectionError):
            await view.remove("a")
        await source.query()
        source.row("a", "confirmed")
        source.rows.finish()
        await asyncio.wait_for(view.wait_ready(), 1)
        assert await view.get("a") == "confirmed"
        assert source.cache.invoke.await_count == i + 1
    await source.close_view(view)


@pytest.mark.parametrize("cancel", [False, True])
async def test_unknown_outcome_withdraws_only_admitting_generation(source: Source, cancel: bool) -> None:
    view = await open_view(source, Filters.always())
    started = asyncio.Event()
    reply: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def delayed(*args: Any) -> None:
        started.set()
        await reply

    source.cache.invoke.side_effect = delayed
    write = asyncio.create_task(view.put("a", "attempt"))
    await asyncio.wait_for(started.wait(), 1)
    if cancel:
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
    else:
        reply.set_exception(TimeoutError("missing terminal"))
        with pytest.raises(TimeoutError, match="missing terminal"):
            await write
    await source.query()
    assert view.status == ViewStatus.RECOVERING
    with pytest.raises(ConnectionError):
        await view.snapshot()
    source.row("a", "peer")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("a") == "peer"
    assert view.metrics.resync_count == 1
    source.cache.invoke.assert_awaited_once()
    await source.close_view(view)


async def test_late_failure_does_not_invalidate_recovered_generation(source: Source) -> None:
    view = await open_view(source, Filters.always())
    held = asyncio.Event()
    started = asyncio.Event()

    async def delayed(*args: Any) -> None:
        started.set()
        await held.wait()
        raise ConnectionError("late error")

    source.cache.invoke.side_effect = delayed
    write = asyncio.create_task(view.remove("a"))
    await asyncio.wait_for(started.wait(), 1)
    view._gap()
    await source.query()
    source.row("a", "fresh")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    held.set()
    with pytest.raises(ConnectionError, match="late error"):
        await write
    assert await view.get("a") == "fresh"
    assert view.metrics.resync_count == 1
    source.cache.invoke.assert_awaited_once()
    await source.close_view(view)
