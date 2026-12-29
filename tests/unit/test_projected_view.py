# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Local mapping must preserve membership, ownership and atomic query publication."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import Mock, patch

import pytest
import pytest_asyncio

from coherence import Filters, NamedMap, ProjectedView, ViewStatus, pof, request_timeout
from coherence.event import MapLifecycleEvent
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_view import Source

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=[(v, codec) for v in (0, 1) for codec in (JSONSerializer, PofSerializer)])
async def source(request: pytest.FixtureRequest) -> AsyncIterator[Source]:
    version, codec = request.param
    src = Source(version, codec())
    try:
        if not version:
            await src.events.change(src.manager._ensure_stream())
        yield src
        src.check_idle()
    finally:
        await src.events.close()


async def begin(source: Source, project: Any, **options: Any) -> asyncio.Task[ProjectedView[Any, Any, Any]]:
    task = asyncio.create_task(NamedMap.projected_view(source.cache, Filters.always(), project, **options))
    await source.subscribe()
    return task


async def test_projected_rows_owned_nullable_and_charged_by_output(source: Source) -> None:
    codec = source.rows.serializer
    portable = codec.format == "pof"
    first, second = (pof.Int32(1), pof.Int64(1)) if portable else (True, 1)
    output = [pof.Int64(2**53 + 1) if portable else 2**53 + 1]
    zero = pof.Int32(0) if portable else 0
    values = {"large": output, "empty": None, None: False, "zero": zero}
    project = Mock(side_effect=lambda v: values[v[:5] if v else v])
    keys = first, second, "null", "zero"
    size = sum(len(codec.serialize_key(k)) for k in keys) + sum(len(codec.serialize(v)) for v in (output, False, zero))
    task = await begin(source, project, max_bytes=size)
    for key, value in zip(keys, ("large" * 1024, "empty", None, "zero")):
        source.row(key, value)
    source.rows.finish()
    view = await task
    assert isinstance(view, ProjectedView) and view.metrics.resident_bytes == size
    assert await view.size() == 4
    assert await view.contains_key(second) and await view.get(second) is None
    assert not await view.contains_key("absent") and await view.get("absent") is None
    assert await view.get("null") is False and await view.get("zero") == zero
    copy = output.copy()
    output.clear()
    snapshot = await view.snapshot()
    assert len(snapshot) == 4
    entry = next(e for e in snapshot if codec.serialize_key(e.key) == codec.serialize_key(first))
    assert entry.value == copy
    entry.value.clear()
    result = await view.get(first)
    assert result == copy
    result.clear()
    assert await view.get(first) == copy and project.call_count == 4
    await source.close_view(view)


async def test_invalid_mapper_rejected_before_registration(source: Source) -> None:
    invalid: Any = "name"
    with pytest.raises(TypeError, match="callable"):
        await NamedMap.projected_view(source.cache, Filters.always(), invalid)


@pytest.mark.parametrize("failure", ["project", "decode", "capacity", "terminal"])
async def test_failure_after_first_projection_leaves_no_image(source: Source, failure: str) -> None:
    codec = source.rows.serializer
    decode = codec.deserialize

    def convert(data: bytes) -> Any:
        if failure == "decode" and data == codec.serialize("SECOND"):
            return None
        return decode(data)

    async def project(value: Any) -> str:
        if failure == "project" and value == "second":
            raise ValueError("projection failed")
        return str(value).upper()

    size = len(codec.serialize_key("a")) + len(codec.serialize("FIRST"))
    errors = {"project": ValueError, "decode": TypeError, "capacity": BufferError, "terminal": ConnectionError}
    with patch.object(codec, "deserialize", side_effect=convert):
        task = await begin(source, project, max_bytes=size if failure == "capacity" else 1000)
        source.row("a", "first")
        source.row("b", "second")
        source.rows.finish(ConnectionError("lost") if failure == "terminal" else None)
        await source.unsubscribe()
        with pytest.raises(errors[failure]):
            await task


@pytest.mark.parametrize("cancel", [False, True])
async def test_awaiting_mapper_obeys_bootstrap_deadline_and_cancellation(source: Source, cancel: bool) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def wait(value: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async with request_timeout(3 if cancel else 0.2):
        task = await begin(source, wait)
    source.row("a", "hold")
    await asyncio.wait_for(started.wait(), 1)
    if cancel:
        task.cancel()
    await source.unsubscribe()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task
    assert stopped.is_set()
    source.rows.assert_closed()


async def test_async_repair_superseded_while_projecting(source: Source) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def project(value: Any) -> str:
        if value == "old":
            started.set()
            await release.wait()
        return str(value).upper()

    task = await begin(source, project)
    source.row("a", "initial")
    source.rows.finish()
    view = await task
    await source.events.event(source.ids[1])
    await source.query()
    source.row("a", "old")
    await asyncio.wait_for(started.wait(), 1)
    await source.events.event(source.ids[1])
    async with asyncio.timeout(1):
        while not view._dirty:
            await asyncio.sleep(0)
    release.set()
    source.rows.finish()
    await source.query()
    assert await view.get("a") == "INITIAL"
    source.row("a", "new")
    source.rows.finish()
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)
    assert await view.get("a") == "NEW"
    await source.close_view(view)


async def test_last_chunk_projection_failure_withdraws_and_reprojects(source: Source) -> None:
    def project(value: Any) -> str:
        if value == "bad":
            raise ValueError("cannot project")
        return str(value).upper()

    task = await begin(source, project)
    source.row("a", "initial")
    source.rows.finish()
    view = await task
    for key in ["a", *map(str, range(256))]:
        await source.events.event(source.ids[1], key_value=key)
    await source.query()
    source.row("a", "unpublished")
    source.rows.finish()
    await source.query()
    codec = source.rows.serializer
    assert view.metrics.pending_bytes == (
        sum(len(codec.serialize_key(k)) for k in ["a", *map(str, range(256))])
        + len(codec.serialize_key("a"))
        + len(codec.serialize("UNPUBLISHED"))
    )
    assert await view.get("a") == "INITIAL"
    source.row("255", "bad")  # Failure must cancel this stream before it completes.
    await source.query()
    assert view.status == ViewStatus.RECOVERING and view.metrics.last_error == "cannot project"
    assert view.metrics.resident_entries == view.metrics.pending_bytes == 0
    with pytest.raises(ConnectionError):
        await view.snapshot()
    source.row("a", "fresh")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("a") == "FRESH" and view.metrics.resync_count == 1
    await source.close_view(view)


async def test_mixed_repair_projects_only_the_dirty_keys(source: Source) -> None:
    codec = source.rows.serializer
    unusual = pof.UserType(10001, 0, ((0, "key"),)) if codec.format == "pof" else 2**32
    project = Mock(side_effect=lambda value: value.upper())
    task = await begin(source, project)
    source.row("other", "keep")
    source.rows.finish()
    view = await task
    project.reset_mock()
    await source.events.event(source.ids[1], key_value=unusual)
    await source.events.event(source.ids[1], key_value="a")
    await source.query()
    assert source.rows.filters == [codec.serialize_control(Filters.always(), query=True)] * 2
    source.row("other", None)  # Mapping an unrelated row would fail.
    source.row("a", "first")
    source.row(unusual, "second")
    source.rows.finish()
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)
    assert project.call_count == 2 and view.metrics.resync_count == 0
    assert await view.get("other") == "KEEP"
    assert await view.get("a") == "FIRST" and await view.get(unusual) == "SECOND"
    await source.close_view(view)


async def test_truncate_cancels_pending_mapper_and_rechecks_generation(source: Source) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def project(value: Any) -> str:
        if value == "stale":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        return str(value).upper()

    task = await begin(source, project)
    source.rows.finish()
    view = await task
    await source.events.event(source.ids[1])
    await source.query()
    source.row("a", "stale")
    await asyncio.wait_for(started.wait(), 1)
    source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
    await source.query()
    assert stopped.is_set() and not view.ready
    source.row("b", "reloaded")
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert not await view.contains_key("a") and await view.get("b") == "RELOADED"
    assert view.metrics.resync_count == 1
    await source.close_view(view)
