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
