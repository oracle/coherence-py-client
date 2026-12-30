# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise independent indexes over one committed full-value view."""

from typing import Any
from unittest.mock import Mock

import pytest

from coherence import CacheView, ViewCapacityError, ViewChangeKind, ViewIndex, pof
from coherence.event import MapLifecycleEvent
from tests.unit import test_view_changes as change_tests
from tests.unit.test_view import Source
from tests.unit.test_view_changes import commit, ready
from tests.unit.test_view_index import settled

pytestmark = pytest.mark.asyncio
source = change_tests.source


async def test_raw_equality_null_and_serialized_ties(source: Source) -> None:
    codec = source.rows.serializer
    frame = codec.serialize_key
    low, high = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (1, 1.0)
    a, b = (low, high) if codec.format == "pof" else (1, True)
    opening = source.open()
    await source.subscribe()
    for k, v in (("z", low), (a, high), (b, low), ("nil", None)):
        source.row(k, v)
    source.rows.finish()
    view = await opening
    with pytest.raises(ViewCapacityError):
        await view.index(max_bytes=view.metrics.resident_bytes - 1)
    async with await view.index() as idx:
        assert idx.resident_bytes == view.metrics.resident_bytes
        assert await idx.keys(None) == ("nil",)
        assert sorted(map(frame, await idx.keys(low))) == sorted(map(frame, ("z", b)))
        assert list(map(frame, await idx.keys(high))) == [frame(a)]
        assert list(map(frame, await idx.range_keys(low, high))) == sorted(map(frame, ("z", a, b)))
        assert await idx.range_keys(low, high, include_lower=False) == ()
    source.cache.add_index.assert_not_called()
    source.cache.remove_index.assert_not_called()
    await source.close_view(view)


async def test_property_indexes_own_results_and_keys(source: Source) -> None:
    codec = source.rows.serializer
    key = pof.UserType(10001, 0, ((0, "a"),)) if codec.format == "pof" else {"id": "a"}
    opening = source.open()
    await source.subscribe()
    source.row(key, ["east", "open"])
    source.row("missing", None)
    source.rows.finish()
    view = await opening
    calls = []

    def region(value: Any) -> Any:
        calls.append(value)
        return value.pop(0) if value is not None else None

    budget = sum(len(codec.serialize_key(k)) for k in (key, "missing")) + len(codec.serialize("east"))
    with pytest.raises(ViewCapacityError):
        await view.index_by(region, max_bytes=budget - 1)
    assert not view._indexes
    async with (
        await view.index_by(region, max_bytes=budget) as regions,
        await view.index_by(lambda v: v[1] if v else "unknown") as states,
        await view.index() as values,
    ):
        assert regions.resident_bytes == budget
        assert await regions.keys(None) == ("missing",)
        assert await states.keys("unknown") == ("missing",)
        assert await states.keys("open") == (key,)
        assert await values.keys(["east", "open"]) == (key,)
        assert await view.get(key) == ["east", "open"]
        calls.clear()
        result = await regions.range_keys("east")
        assert result == (key,) and result[0] is not key
        if isinstance(result[0], dict):
            result[0].clear()
        assert await regions.keys("east") == (key,)
        assert calls == []
        await regions.close()
        assert not states.closed and not values.closed
    assert not view._indexes
    await source.close_view(view)


async def test_final_batch_accounting_and_overflow(source: Source) -> None:
    view = await ready(source, ["red", "large" * 100])
    codec = source.rows.serializer
    limit = len(codec.serialize_key("a")) + len(codec.serialize("red"))
    assert limit < view.metrics.resident_bytes
    async with (
        await view.index_by(lambda v: v[0], max_bytes=limit) as colors,
        await view.index_by(lambda v: v[1]) as names,
        view.changes(key="b") as changes,
    ):
        assert (await anext(changes)).kind == ViewChangeKind.SYNCHRONIZED
        await source.events.event(source.ids[1], key_value="b")
        await source.events.event(source.ids[0])
        await source.query()
        source.row("b", ["sky", "B"])
        source.rows.finish()
        assert (await anext(changes)).kind == ViewChangeKind.INSERT
        assert await colors.keys("sky") == ("b",)
        assert colors.resident_bytes == limit and not await colors.keys("red")
        await commit(source, view, ["sun", "A"])
        assert colors.closed and colors.resident_bytes == 0
        with pytest.raises(ViewCapacityError):
            await colors.range_keys()
        assert await names.range_keys() == ("a", "b")
        assert await view.size() == 2
    await source.close_view(view)


async def test_extractor_failure_retires_only_its_index(source: Source) -> None:
    view = await ready(source, "ok")

    async def invalid(value: Any) -> str:
        return "invalid"

    with pytest.raises(TypeError, match="synchronous"):
        await view.index_by(invalid)
    with pytest.raises(TypeError, match="extractor"):
        await view.index_by(None)  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        await view.index_by(lambda value: {}[value])
    assert not view._indexes
    extract = Mock(side_effect=lambda value: {"ok": "old"}[value])
    async with (
        await view.index_by(extract) as broken,
        await view.index_by(lambda v: v.upper()) as healthy,
        await view.index() as whole,
        view.changes(match=lambda k, v: v == "bad") as changes,
    ):
        assert (await anext(changes)).kind == ViewChangeKind.SYNCHRONIZED
        await commit(source, view, "bad")
        assert (await anext(changes)).new == "bad"
        with pytest.raises(KeyError):
            await broken.keys("old")
        assert broken.closed and broken.resident_bytes == 0
        assert await whole.keys("bad") == ("a",)
        assert await healthy.keys("BAD") == ("a",)
        await commit(source, view, "next")
        assert extract.call_count == 2 and await whole.keys("next") == ("a",)
    await source.close_view(view)


@pytest.mark.parametrize("during_build", [True, False])
async def test_withdrawal_in_callback_and_explicit_rebuild(source: Source, during_build: bool) -> None:
    view = await ready(source, "old")

    def reset(value: str) -> str:
        if during_build or value == "stale":
            source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return value

    whole = await view.index()
    if during_build:
        with pytest.raises(ConnectionError):
            await view.index_by(reset)
    else:
        idx = await view.index_by(reset)
        await source.events.event(source.ids[1])
        await source.query()
        source.row("a", "stale")
        source.rows.finish()
    await source.query()
    assert whole.closed and not view._indexes
    source.row("b", "fresh")
    source.rows.finish()
    await view.wait_ready()
    assert not view._indexes
    if not during_build:
        with pytest.raises(ConnectionError):
            await idx.keys("stale")
    async with await view.index_by(str.upper) as replacement:
        assert replacement.generation > whole.generation
        assert await replacement.keys("FRESH") == ("b",)
    await source.close_view(view)


async def test_attach_during_extraction_and_observe_atomic_repair(source: Source) -> None:
    view: CacheView[Any, Any] = await ready(source, "before")
    late: list[ViewIndex[Any, Any]] = []
    seen = []

    def attach(value: Any) -> str:
        if value == "after":
            late.append(ViewIndex(view, extract=str.upper))
        return value

    def observer(key: Any, value: Any) -> bool:
        if value == "after":
            seen.append((idx.resident_bytes, late[0].resident_bytes, view.metrics.resident_bytes))
        return True

    async with await view.index_by(attach) as idx, view.changes(match=observer):
        await commit(source, view, "after")
        assert len(late) == 1 and await late[0].keys("AFTER") == ("a",)
        assert seen == [(view.metrics.resident_bytes,) * 3]
    await source.close_view(view)
    assert late[0].closed


@pytest.mark.parametrize("fail", [False, True])
async def test_superseded_repair_drops_property_results_and_errors(source: Source, fail: bool) -> None:
    view = await ready(source, "old")

    def extract(value: str) -> str:
        if value == "stale":
            view._mark(Mock(_key_bytes=source.rows.serializer.serialize_key("a")))
            if fail:
                raise ValueError("superseded")
            return "large" * 100
        return value

    async with await view.index_by(extract, max_bytes=view.metrics.resident_bytes) as index:
        await source.events.event(source.ids[1])
        await source.query()
        source.row("a", "stale")
        source.rows.finish()
        await source.query()
        assert await index.keys("old") == ("a",)
        source.row("a", "new")
        source.rows.finish()
        await settled(view)
        assert await index.keys("new") == ("a",)
        assert not await index.keys("old")
    await source.close_view(view)
