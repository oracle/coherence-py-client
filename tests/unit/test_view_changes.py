# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Drive committed change delivery independently of the listener and query streams."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import patch

import pytest
import pytest_asyncio

from coherence import CacheView, Filters, NamedMap, ViewCapacityError, ViewChange, ViewChangeKind, pof
from coherence.event import MapLifecycleEvent
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_view import Source

pytestmark = pytest.mark.asyncio
Kind = ViewChangeKind


@pytest_asyncio.fixture(params=[(v, codec) for v in (0, 1) for codec in (JSONSerializer, PofSerializer)])
async def source(request: pytest.FixtureRequest) -> AsyncIterator[Source]:
    version, codec = request.param
    src = Source(version, codec())
    try:
        if not version:
            await src.events.change(src.manager._ensure_stream())
        async with asyncio.timeout(5):
            yield src
        src.check_idle()
    finally:
        await src.events.close()


async def ready(src: Source, value: Any, **options: Any) -> CacheView[Any, Any]:
    task = src.open(**options)
    await src.subscribe()
    src.row("a", value)
    src.rows.finish()
    return await task


async def commit(src: Source, view: Any, value: Any) -> None:
    await src.events.event(src.ids[1])
    await src.query()
    src.row("a", value)
    src.rows.finish()
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)


async def test_lazy_detached_commits_and_nullable_sides(source: Source) -> None:
    view = await ready(source, "before")
    first = view.changes()
    assert not view._subscriptions
    await commit(source, view, None)
    assert await anext(first) == ViewChange(Kind.INSERT, 1, "a", new=None)
    assert await anext(first) == ViewChange(Kind.SYNCHRONIZED, 1)
    async with view.changes() as second:
        await commit(source, view, ["now"])
        change = await anext(first)
        assert change == ViewChange(Kind.UPDATE, 1, "a", None, ["now"])
        change.new.clear()
        assert await view.get("a") == ["now"]
        assert await anext(second) == ViewChange(Kind.INSERT, 1, "a")
        assert await anext(second) == ViewChange(Kind.SYNCHRONIZED, 1)
        assert await anext(second) == ViewChange(Kind.UPDATE, 1, "a", None, ["now"])
        await commit(source, view, ["now"])
        await source.events.event(source.ids[0])
        await source.query()
        source.rows.finish()
        assert await anext(first) == ViewChange(Kind.DELETE, 1, "a", old=["now"])
    assert second.closed and not first.closed
    await first.aclose()
    await first.close()
    assert not view._subscriptions
    await source.close_view(view)


async def test_identity_and_raw_frame_equality(source: Source) -> None:
    codec = source.rows.serializer
    first, second = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (True, 1)
    task = source.open()
    await source.subscribe()
    source.row(first, first)
    source.row(second, second)
    source.rows.finish()
    view = await task
    async with view.changes() as stream:
        assert {
            (codec.serialize_key(c.key), codec.serialize(c.new)) for c in (await anext(stream), await anext(stream))
        } == {(codec.serialize_key(key), codec.serialize(key)) for key in (first, second)}
        assert (await anext(stream)).kind == Kind.SYNCHRONIZED
        await source.events.event(source.ids[1], key_value=first)
        await source.query()
        source.row(first, second)
        source.rows.finish()
        update = await asyncio.wait_for(anext(stream), 1)
        assert update.kind == Kind.UPDATE
        assert type(update.old) is type(first) and type(update.new) is type(second)
    await source.close_view(view)


async def test_queue_limits_count_markers_and_both_frames(source: Source) -> None:
    view = await ready(source, "old")
    codec = source.rows.serializer
    size = sum(len(codec.serialize(v)) for v in ("a", "old", "new"))
    for options in ({"max_pending": 0}, {"max_bytes": True}):
        with pytest.raises(ValueError):
            view.changes(**options)
    small = view.changes(max_pending=1)
    with pytest.raises(ViewCapacityError):
        await anext(small)
    assert small.closed
    with pytest.raises(StopAsyncIteration):
        await anext(small)
    async with view.changes(max_bytes=size - 1) as slow, view.changes(max_bytes=size) as exact:
        for stream in (slow, exact):
            await anext(stream)
            await anext(stream)
        await commit(source, view, "new")
        with pytest.raises(ViewCapacityError):
            await anext(slow)
        assert await anext(exact) == ViewChange(Kind.UPDATE, 1, "a", "old", "new")
        assert len(view._subscriptions) == 1 and await view.get("a") == "new"
    await source.close_view(view)


async def test_reset_replaces_unread_changes_and_publishes_reconciled_image(source: Source) -> None:
    view = await ready(source, "initial")
    async with view.changes(max_pending=3) as stream:
        await commit(source, view, "queued")
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        await source.query()
        assert await anext(stream) == ViewChange(Kind.RESET, 1)
        async with view.changes() as late:
            source.row("a", "private")
            await source.events.event(source.ids[1])
            await asyncio.sleep(0)
            source.rows.finish()
            await source.query()
            source.row("a", "fresh")
            source.rows.finish()
            for sub in (stream, late):
                assert await anext(sub) == ViewChange(Kind.INSERT, 2, "a", new="fresh")
                assert await anext(sub) == ViewChange(Kind.SYNCHRONIZED, 2)
    await source.close_view(view)


async def test_no_partial_projection_notice_on_last_chunk_failure(source: Source) -> None:
    def project(value: Any) -> str:
        if value == "bad":
            raise ValueError("projection failed")
        return value[0]

    task = asyncio.create_task(NamedMap.projected_view(source.cache, Filters.always(), project))
    await source.subscribe()
    source.row("a", "initial")
    source.rows.finish()
    view = await task
    async with view.changes() as stream:
        assert await anext(stream) == ViewChange(Kind.INSERT, 1, "a", new="i")
        await anext(stream)
        await commit(source, view, "ignored")
        pending = asyncio.create_task(anext(stream))
        for key in ["a", *map(str, range(256))]:
            await source.events.event(source.ids[1], key_value=key)
        await source.query()
        source.row("a", "partial")
        source.rows.finish()
        await source.query()
        assert not pending.done()
        source.row("255", "bad")
        await source.query()
        assert await pending == ViewChange(Kind.RESET, 1)
        source.rows.finish()
        assert await anext(stream) == ViewChange(Kind.SYNCHRONIZED, 2)
    await source.close_view(view)


async def test_cancel_pending_read_or_close_wakes_waiters(source: Source) -> None:
    view = await ready(source, "v")
    for stop in ("cancel", "close", "parent"):
        stream = view.changes()
        await anext(stream)
        await anext(stream)
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="one pending"):
            await anext(stream)
        if stop == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            if stop == "close":
                await stream.close()
            else:
                await source.close_view(view)
            with pytest.raises(StopAsyncIteration):
                await pending
        assert stream.closed and not view._subscriptions


async def test_failed_view_discards_queue_and_forwards_error_once(source: Source) -> None:
    view = await ready(source, "v", max_entries=1)
    async with view.changes() as stream:
        await source.events.event(source.ids[1], key_value="b")
        await source.query()
        source.row("b", "second")
        source.rows.finish()
        await source.unsubscribe()
        with pytest.raises(ViewCapacityError):
            await anext(stream)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    await view.close()


async def test_bad_decoder_fails_only_one_consumer(source: Source) -> None:
    view = await ready(source, "v")
    failed = view.changes()
    async with view.changes() as sibling:
        with patch.object(source.rows.serializer, "deserialize", side_effect=ValueError("decoder")):
            with pytest.raises(ValueError, match="decoder"):
                await anext(failed)
        assert failed.closed and await anext(sibling) == ViewChange(Kind.INSERT, 1, "a", new="v")
        assert view.ready
    await source.close_view(view)


async def test_generation_retired_inside_decoder_discards_inflight_item(source: Source) -> None:
    view = await ready(source, "old")
    codec = source.rows.serializer
    decode = codec.deserialize

    def retire(frame: bytes) -> Any:
        value = decode(frame)
        if value == "old":
            source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return value

    async with view.changes() as stream:
        with patch.object(codec, "deserialize", side_effect=retire):
            assert await anext(stream) == ViewChange(Kind.RESET, 1)
        await source.query()
        source.rows.finish()
        assert await anext(stream) == ViewChange(Kind.SYNCHRONIZED, 2)
    await source.close_view(view)


async def test_suppressed_late_chunk_never_emits_superseded_value(source: Source) -> None:
    view = await ready(source, "old")
    async with view.changes() as stream:
        await anext(stream)
        await anext(stream)
        await source.events.event(source.ids[1])
        await source.query()
        source.row("a", "superseded")
        await source.events.event(source.ids[1])
        async with asyncio.timeout(1):
            while not view._dirty:
                await asyncio.sleep(0)
        source.rows.finish()
        await source.query()
        source.row("a", "latest")
        source.rows.finish()
        assert await asyncio.wait_for(anext(stream), 1) == ViewChange(Kind.UPDATE, 1, "a", "old", "latest")
    await source.close_view(view)


async def test_filter_before_count_and_byte_limits(source: Source) -> None:
    codec = source.rows.serializer
    huge = "x" * 1024
    task = source.open()
    await source.subscribe()
    for key in ("a", "b", "c"):
        source.row(key, huge)
    source.rows.finish()
    view = await task
    size = len(codec.serialize_key("a")) + len(codec.serialize("yes"))
    with pytest.raises(ValueError, match="either"):
        view.changes(key="a", match=lambda k, v: True)
    async with view.changes(match=lambda k, v: v == "yes", max_pending=1, max_bytes=size) as stream:
        assert await anext(stream) == ViewChange(Kind.SYNCHRONIZED, 1)
        await commit(source, view, huge + "b")
        await commit(source, view, "yes")
        assert await anext(stream) == ViewChange(Kind.INSERT, 1, "a", new="yes")
        await commit(source, view, huge)
        assert await anext(stream) == ViewChange(Kind.DELETE, 1, "a", old="yes")
        await commit(source, view, "yes")
        await commit(source, view, huge)
        with pytest.raises(ViewCapacityError):
            await anext(stream)
    assert view.ready and await view.get("a") == huge
    await source.close_view(view)


async def test_exact_subscription_and_null_transition(source: Source) -> None:
    codec = source.rows.serializer
    a, b = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (True, 1)
    task = source.open()
    await source.subscribe()
    source.row(a, "outside")
    source.row(b, None)
    source.rows.finish()
    view = await task
    async with (
        view.changes(key=b, max_pending=2) as one,
        view.changes(match=lambda k, v: v != "outside") as selected,
    ):
        for stream in (one, selected):
            item = await anext(stream)
            assert item.kind == Kind.INSERT and type(item.key) is type(b) and item.new is None
            assert (await anext(stream)).kind == Kind.SYNCHRONIZED
        for key, value, expected in (
            (a, None, ViewChange(Kind.INSERT, 1, a)),
            (a, "inside", ViewChange(Kind.UPDATE, 1, a, None, "inside")),
            (a, "outside", ViewChange(Kind.DELETE, 1, a, "inside")),
            (b, "outside", ViewChange(Kind.DELETE, 1, b)),
        ):
            await source.events.event(source.ids[1], key_value=key)
            await source.query()
            source.row(key, value)
            source.rows.finish()
            change = await anext(selected)
            assert change == expected and type(change.key) is type(key)
        update = await anext(one)
        assert type(update.key) is type(b) and update.kind == Kind.UPDATE and update.new == "outside"
    await source.close_view(view)


async def test_predicate_failure_discards_pending_and_is_detached(source: Source) -> None:
    view = await ready(source, ["old"])

    def mutate(key: Any, value: Any) -> bool:
        if value.pop() == "bad":
            raise LookupError("bad value")
        return True

    async def invalid(key: Any, value: Any) -> bool:
        return True

    for match in (invalid, lambda k, v: 1):
        stream = view.changes(match=match)
        with pytest.raises(TypeError, match="synchronous bool"):
            await anext(stream)
        assert stream.closed
    async with view.changes(match=mutate) as selected, view.changes(key="a") as other:
        assert (await anext(selected)).new == ["old"]
        await commit(source, view, ["bad"])
        with pytest.raises(LookupError, match="bad value"):
            await anext(selected)
        assert selected.closed and not other.closed
        assert (await anext(other)).new == ["old"]
        assert (await anext(other)).kind == Kind.SYNCHRONIZED
        assert (await anext(other)).new == ["bad"]
        assert await view.get("a") == ["bad"]
    await source.close_view(view)


async def test_reentrant_gap_during_selection(source: Source) -> None:
    view = await ready(source, "before")

    def truncate(key: Any, value: Any) -> bool:
        if value == "withdraw":
            assert view.metrics.resident_entries == 2
            source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return value != "hidden"

    async with view.changes(match=truncate) as sub, view.changes(key="a") as exact:
        await source.events.event(source.ids[1])
        await source.query()
        await source.events.event(source.ids[1], key_value="b")
        while "b" not in view._dirty.values():
            await asyncio.sleep(0)
        source.row("a", "updated")
        source.rows.finish()
        await source.query()
        source.row("b", "withdraw")
        source.rows.finish()
        await source.query()
        for stream in (sub, exact):
            assert await anext(stream) == ViewChange(Kind.RESET, 1)
        source.row("b", "hidden")
        source.row("a", "fresh")
        source.rows.finish()
        for stream in (sub, exact):
            assert await anext(stream) == ViewChange(Kind.INSERT, 2, "a", new="fresh")
            assert await anext(stream) == ViewChange(Kind.SYNCHRONIZED, 2)
    await source.close_view(view)


async def test_separate_staging_and_selected_capacity(source: Source) -> None:
    view = await ready(source, "no")
    evaluated = []

    def select(k: Any, v: Any) -> bool:
        evaluated.append(v)
        return v == "yes"

    with pytest.raises(ValueError):
        view.changes(match=select, staging_bytes=4)
    with pytest.raises(ValueError):
        view.changes(staging_pending=3, staging_bytes=10)
    for limits in [dict(staging_pending=1, staging_bytes=1000), dict(staging_pending=5, staging_bytes=1)]:
        async with view.changes(match=select, **limits) as stream:
            with pytest.raises(ViewCapacityError, match="staging"):
                await anext(stream)
    assert not evaluated and view.ready
    async with view.changes(match=select, staging_pending=2, staging_bytes=1000, max_pending=1) as stream:
        assert not evaluated
        assert (await anext(stream)).kind == Kind.SYNCHRONIZED
        assert evaluated == ["no"]
        await commit(source, view, "yes")
        assert (await anext(stream)).kind == Kind.INSERT
        await commit(source, view, None)
        assert (await anext(stream)).kind == Kind.DELETE
        await commit(source, view, "yes")
        await commit(source, view, "no")
        async with asyncio.timeout(1):
            while not stream.closed:
                await asyncio.sleep(0)
        with pytest.raises(ViewCapacityError, match="subscription"):
            await anext(stream)
    assert view.ready
    await source.close_view(view)


async def test_retired_staged_rows_discarded(source: Source) -> None:
    view = await ready(source, "old")
    seen = []

    def retired(key: Any, value: Any) -> bool:
        seen.append(value)
        return True

    async with view.changes(match=retired, staging_pending=4, staging_bytes=1000) as stream:
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        assert (await anext(stream)).kind == Kind.RESET
        assert seen == []
        await source.query()
        source.row("a", "new")
        source.rows.finish()
        assert (await anext(stream)).new == "new"
        assert (await anext(stream)).kind == Kind.SYNCHRONIZED
        assert seen == ["new"]
    await source.close_view(view)
