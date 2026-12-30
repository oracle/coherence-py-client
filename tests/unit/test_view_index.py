# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""One-generation local equality indexes under controlled repair and recovery."""

import asyncio
from typing import Any
from unittest.mock import Mock, patch

import pytest

from coherence import ProjectedView, ViewCapacityError, ViewChangeKind, ViewIndex, pof
from coherence.event import MapLifecycleEvent
from tests.unit import test_projected_view as projected
from tests.unit.test_view import Source

pytestmark = pytest.mark.asyncio
source = projected.source


async def ready(source: Source, **options: Any) -> ProjectedView[Any, Any, Any]:
    task = await projected.begin(source, lambda value: value, **options)
    source.row("a", "old")
    source.rows.finish()
    return await task


async def settled(view: ProjectedView[Any, Any, Any]) -> None:
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)
    assert view.ready


async def test_lookups_are_local_detached_and_wire_exact(source: Source) -> None:
    codec = source.rows.serializer
    first, second = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (True, 1)
    record = pof.UserType(10001, 0, ((0, "key"),)) if codec.format == "pof" else {"key": "a"}
    project = Mock(side_effect=lambda value: value)
    task = await projected.begin(source, project)
    for key, value in [(first, first), (second, first), ("other", second), ("null", None), (record, ["tag"])]:
        source.row(key, value)
    source.rows.finish()
    view = await task
    size = view.metrics.resident_bytes
    for invalid in (0, -1, True):
        with pytest.raises(ValueError):
            await view.index(max_bytes=invalid)
    with pytest.raises(ViewCapacityError):
        await view.index(max_bytes=size - 1)
    assert not view._indexes
    async with await view.index(max_bytes=size) as index:
        assert isinstance(index, ViewIndex) and index.resident_bytes == size and index.generation == 1
        assert sorted(map(codec.serialize_key, await index.keys(first))) == sorted(
            map(codec.serialize_key, (first, second))
        )
        assert await index.keys(second) == ("other",)
        assert await index.keys(None) == ("null",)
        assert not await index.keys("missing")
        (key,) = await index.keys(["tag"])
        assert key == record and key is not (await index.keys(["tag"]))[0]
        if isinstance(key, dict):
            key.clear()
            assert await index.keys(["tag"]) == (record,)
        assert project.call_count == 5 and len(source.rows.filters) == 1
        source.cache.add_index.assert_not_called()
    await index.close()
    assert index.closed and not view._indexes and view.ready
    source.cache.remove_index.assert_not_called()
    with pytest.raises(RuntimeError, match="closed"):
        await index.keys(None)
    await source.close_view(view)


async def test_budget_on_final_batch_and_independent_overflow(source: Source) -> None:
    view = await ready(source)
    async with await view.index(max_bytes=view.metrics.resident_bytes) as small, await view.index() as large:
        # Insert first. The final batch fits exactly after the matching deletion.
        await source.events.event(source.ids[1], key_value="b")
        await source.events.event(source.ids[0])
        await source.query()
        source.row("b", "new")
        source.rows.finish()
        await settled(view)
        assert await small.keys("new") == ("b",) and not await small.keys("old")
        await source.events.event(source.ids[1])
        await source.query()
        source.row("a", "new")
        source.rows.finish()
        await settled(view)
        assert small.closed and small.resident_bytes == 0 and len(view._indexes) == 1
        with pytest.raises(ViewCapacityError):
            await small.keys("new")
        with pytest.raises(ViewCapacityError):
            await small.range_keys()
        assert sorted(await large.range_keys()) == ["a", "b"]
        assert sorted(await large.keys("new")) == ["a", "b"]
        assert large.resident_bytes == view.metrics.resident_bytes
        await source.events.event(source.ids[1])
        await source.query()
        source.row("a", None)
        source.rows.finish()
        await settled(view)
        assert await large.keys(None) == ("a",) and await large.keys("new") == ("b",)
    assert view.ready
    await source.close_view(view)


async def test_attach_during_repair_and_publish_with_changes(source: Source) -> None:
    view = await ready(source)
    for key in ["a", *map(str, range(256))]:
        await source.events.event(source.ids[1], key_value=key)
    await source.query()
    source.row("a", "superseded")
    source.rows.finish()
    await source.query()
    async with await view.index() as index, view.changes() as stream:
        assert await index.keys("old") == ("a",) and not await index.keys("superseded")
        assert (await anext(stream)).kind == ViewChangeKind.INSERT
        assert (await anext(stream)).kind == ViewChangeKind.SYNCHRONIZED
        await source.events.event(source.ids[0])
        async with asyncio.timeout(1):
            while not view._dirty:
                await asyncio.sleep(0)
        source.row("255", "clean")
        source.rows.finish()
        await source.query()
        assert (await anext(stream)).key == "255"
        assert await index.keys("clean") == ("255",) and await index.keys("old") == ("a",)
        assert not await index.keys("superseded")
        source.row("a", "latest")
        source.rows.finish()
        assert (await anext(stream)).new == "latest"
        assert await index.keys("latest") == ("a",) and not await index.keys("old")
    await source.close_view(view)


async def test_failed_repair_retires_index_and_requires_explicit_rebuild(source: Source) -> None:
    view = await ready(source)
    index = await view.index()
    await source.events.event(source.ids[1])
    await source.query()
    source.row("a", "private")
    assert await index.keys("old") == ("a",)
    source.rows.finish(ConnectionError("lost terminal"))
    await source.query()
    assert index.closed and not view._indexes and not view.ready
    with pytest.raises(ConnectionError):
        await view.index()
    with pytest.raises(ConnectionError):
        await index.keys("private")
    source.row("a", "current")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    with pytest.raises(ConnectionError):
        await index.keys("current")
    fresh = await view.index()
    assert fresh.generation == 2 and await fresh.keys("current") == ("a",)
    await source.close_view(view)
    assert fresh.closed
    with pytest.raises(RuntimeError, match="closed"):
        await fresh.keys("current")


@pytest.mark.parametrize("when", ["encoding", "decoding"])
async def test_reentrant_withdrawal_cannot_leak_results(source: Source, when: str) -> None:
    view = await ready(source)
    index = await view.index()
    codec = source.rows.serializer
    method = "serialize" if when == "encoding" else "deserialize_key"
    original = getattr(codec, method)

    def retire(value: Any) -> Any:
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return original(value)

    with patch.object(codec, method, side_effect=retire):
        with pytest.raises(ConnectionError, match="retired"):
            await index.keys("old")
    assert index.closed and not index._buckets
    await source.query()
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    await source.close_view(view)


async def test_invalid_lookup_never_poisons_index(source: Source) -> None:
    view = await ready(source)
    async with await view.index() as index:
        with patch.object(source.rows.serializer, "deserialize", return_value=False):
            with pytest.raises(TypeError, match="changed type"):
                await index.keys("old")
        assert await index.keys("old") == ("a",)
    await source.close_view(view)
