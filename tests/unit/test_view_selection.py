# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Local reads on a single published generation."""

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from coherence import pof
from coherence.event import MapLifecycleEvent
from tests.unit import test_projected_view as projected
from tests.unit.test_view import Source
from tests.unit.test_view_index import settled

pytestmark = pytest.mark.asyncio
source = projected.source


async def test_detached_and_reentrant_selection(source: Source) -> None:
    opening = source.open()
    await source.subscribe()
    source.row("a", ["first"])
    source.row("b", ["second"])
    source.row("null", None)
    source.rows.finish()
    view = await opening
    first = True

    async def match(key: str, value: Any) -> bool:
        nonlocal first
        if first:
            first = False
            await source.events.event(source.ids[1], key_value="b")
            await source.query()
            source.row("b", ["updated"])
            source.rows.finish()
            await settled(view)
            assert await view.get("b") == ["updated"]
        return value is not None

    rows = await view.select(match)
    assert {e.key: e.value for e in rows} == {"a": ["first"], "b": ["second"]}
    for row in rows:
        row.value.clear()
    assert await view.get("a") == ["first"]
    assert await view.get("b") == ["updated"]
    assert len(await view.select()) == 3
    assert [e.key for e in await view.select(lambda k, v: v is None)] == ["null"]
    with pytest.raises(TypeError, match="bool"):
        await view.select(lambda k, v: 1)
    with pytest.raises(ZeroDivisionError):
        await view.select(lambda k, v: 1 / 0)
    assert view.ready
    await source.close_view(view)


async def test_withdrawn_selection_never_yields_old_rows(source: Source) -> None:
    task = await projected.begin(source, lambda v: v)
    source.row("a", "old")
    source.rows.finish()
    view = await task

    async def truncate(key: str, value: str) -> bool:
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        await source.query()
        source.row("b", "new")
        source.rows.finish()
        await asyncio.wait_for(view.wait_ready(), 2)
        return True

    with pytest.raises(ConnectionError, match="retired"):
        await view.select(truncate)
    assert [(e.key, e.value) for e in await view.select()] == [("b", "new")]
    await source.close_view(view)


async def test_range_bounds_ties_and_exact_widths(source: Source) -> None:
    portable = source.rows.serializer.format == "pof"
    number = pof.Int64 if portable else int
    low, high = number(2**53), number(2**53 + 1)
    a, b = (pof.Int32(1), pof.Int64(1)) if portable else (1, 1.0)
    task = await projected.begin(source, lambda v: v)
    for key, value in (("last", high), ("left", a), ("null", None), ("first", number(-1)), ("right", b), ("next", low)):
        source.row(key, value)
    source.rows.finish()
    view = await task
    async with await view.index(max_bytes=view.metrics.resident_bytes) as idx:
        assert await idx.keys(None) == ("null",)
        assert await idx.keys(a) == ("left",)
        assert await idx.keys(b) == ("right",)
        assert await idx.range_keys(lower=low) == ("next", "last")
        assert await idx.range_keys(lower=low, include_lower=False) == ("last",)
        assert await idx.range_keys(upper=b, include_upper=False) == ("first",)
        assert await idx.range_keys(high, low) == ()
        assert sorted(await idx.range_keys(a, b)) == ["left", "right"]
        for include_lower in (False, True):
            for include_upper in (False, True):
                result = await idx.range_keys(a, low, include_lower=include_lower, include_upper=include_upper)
                assert sorted(result) == sorted(
                    (["left", "right"] if include_lower else []) + (["next"] if include_upper else [])
                )
        assert idx.resident_bytes == view.metrics.resident_bytes
        assert len(await view.select(lambda k, v: v is not None)) == 5
    with pytest.raises(RuntimeError, match="closed"):
        await idx.range_keys()
    await source.close_view(view)


async def test_directory_reuse_and_invalidation(source: Source) -> None:
    task = await projected.begin(source, lambda v: v)
    for n in range(64):
        source.row(str(n), f"{n:02}")
    source.rows.finish()
    view = await task
    async with await view.index() as idx:
        assert await idx.range_keys("18", "20") == ("18", "19", "20")
        codec = source.rows.serializer
        with patch.object(codec, "deserialize", wraps=codec.deserialize) as decode:
            assert await idx.range_keys("19", "19") == ("19",)
            assert decode.call_count < 32
        await source.events.event(source.ids[1], key_value="19")
        await source.query()
        source.row("19", "19a")
        source.rows.finish()
        await settled(view)
        assert await idx.range_keys("19", "19") == ()
        assert await idx.range_keys("19a", "20") == ("19", "20")
        with pytest.raises(TypeError, match="mix"):
            await idx.range_keys(pof.Int32(1) if codec.format == "pof" else 1)
        with pytest.raises(TypeError, match="bool"):
            await idx.range_keys(include_lower=1)
    await source.close_view(view)


async def test_non_orderable_values_keep_equality(source: Source) -> None:
    task = await projected.begin(source, lambda v: v)
    source.row("a", ["tag"])
    source.rows.finish()
    view = await task
    async with await view.index() as idx:
        with pytest.raises(TypeError, match="numeric"):
            await idx.range_keys()
        assert await idx.keys(["tag"]) == ("a",)
        selected = await view.select()
        selected[0].value.clear()
        assert await view.get("a") == ["tag"]
    await source.close_view(view)


@pytest.mark.parametrize("method", ["serialize", "deserialize", "deserialize_key"])
async def test_codec_withdrawal_during_range(source: Source, method: str) -> None:
    task = await projected.begin(source, lambda v: v)
    source.row("a", "tag")
    source.rows.finish()
    view = await task
    idx = await view.index()
    codec = source.rows.serializer
    original = getattr(codec, method)

    def withdraw(value: Any) -> Any:
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return original(value)

    with patch.object(codec, method, side_effect=withdraw):
        with pytest.raises(ConnectionError, match="retired"):
            await idx.range_keys("a" if method == "serialize" else None)
    assert idx.closed
    assert idx._order is None
    await source.query()
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 2)
    await source.close_view(view)


async def test_nan_and_signed_zero_ranks(source: Source) -> None:
    number = pof.Float64 if source.rows.serializer.format == "pof" else float
    task = await projected.begin(source, lambda v: v)
    for key, value in (("high", 1.0), ("zero", 0.0), ("negative", -0.0), ("nan", float("nan")), ("low", -1.0)):
        source.row(key, number(value))
    source.rows.finish()
    view = await task
    async with await view.index() as idx:
        assert await idx.keys(number(-0.0)) == ("negative",)
        assert await idx.keys(number(0.0)) == ("zero",)
        assert sorted(await idx.range_keys(number(0.0), number(-0.0))) == ["negative", "zero"]
        assert await idx.range_keys(upper=number(-1.0)) == ("nan", "low")
        assert await idx.range_keys(upper=number(float("nan")), include_upper=False) == ()
    await source.close_view(view)


async def test_null_only_and_mixed_projections(source: Source) -> None:
    task = await projected.begin(source, lambda v: v)
    source.row("null", None)
    source.rows.finish()
    view = await task
    number = pof.Int32(1) if source.rows.serializer.format == "pof" else 1
    async with await view.index() as idx:
        assert await idx.range_keys() == ()
        assert await idx.keys(None) == ("null",)
        for key, value in (("x", "text"), ("n", number)):
            await source.events.event(source.ids[1], key_value=key)
            await source.query()
            source.row(key, value)
            source.rows.finish()
            await settled(view)
        with pytest.raises(TypeError, match="mix"):
            await idx.range_keys()
        assert await idx.keys(number) == ("n",)
        assert await idx.keys("text") == ("x",)
    await source.close_view(view)


async def test_order_after_filter_and_serialized_ties(source: Source) -> None:
    frame = source.rows.serializer.serialize_key
    first, second = (pof.Int32(1), pof.Int64(1)) if source.rows.serializer.format == "pof" else (True, 1)
    task = await projected.begin(source, lambda v: v)
    for key, value in ((second, "tied"), (first, "tied"), ("z", None), ("a", "first")):
        source.row(key, value)
    source.rows.finish()
    view = await task

    async def order(key: Any, value: Any) -> str:
        assert value is not None and await view.contains_key(key)
        return value

    ties = sorted(map(frame, (first, second)))
    for reverse in (False, True):
        rows = await view.select(lambda k, v: v is not None, order_by=order, reverse=reverse)
        assert [frame(row.key) for row in rows] == (ties + [frame("a")] if reverse else [frame("a")] + ties)
    with pytest.raises(TypeError):
        await view.select(order_by=lambda k, v: v)
    with pytest.raises(ValueError):
        await view.select(reverse=True)
    assert view.ready
    await source.close_view(view)


async def test_order_callback_withdrawal(source: Source) -> None:
    task = source.open()
    await source.subscribe()
    source.row("a", "before")
    source.rows.finish()
    view = await task

    def withdraw(key: Any, value: Any) -> Any:
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return key

    with pytest.raises(ConnectionError):
        await view.select(order_by=withdraw)
    await source.query()
    source.rows.finish()
    await view.wait_ready()
    assert await view.select(order_by=withdraw) == ()
    await source.close_view(view)
