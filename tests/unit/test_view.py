# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Drive subscription acknowledgements independently of the query stream."""

import asyncio
from typing import Any, AsyncIterator

import pytest
import pytest_asyncio
from pymitter import EventEmitter

from coherence import CacheView, Filters, NamedMap, ViewStatus, request_timeout
from coherence.event import MapLifecycleEvent
from tests.unit.test_repair import Transport
from tests.unit.test_subscriptions import Wire

pytestmark = pytest.mark.asyncio


class Source:
    def __init__(self, version: int):
        self.events = Wire(version)
        self.manager = self.events.manager
        self.manager._emitter = EventEmitter()
        self.rows = Transport(version, self.events.serializer)
        self.cache = self.rows.cache
        self.cache._events_manager = self.manager
        self.ids: list[int] = []

    def open(self, **limits: int) -> asyncio.Task[CacheView[Any, Any]]:
        return asyncio.create_task(NamedMap.view(self.cache, Filters.always(), **limits))

    async def subscribe(self) -> None:
        for lite, mask in [(True, 0x14), (False, 0x29)]:
            request = await self.events.next()
            assert request.subscribe
            assert request.lite == lite
            assert self.manager._filter_id_listener_group_map[request.filterId].target.mask == mask
            assert not self.rows.sent.is_set()
            self.ids.append(request.filterId)
            self.events.respond(request)
        await self.query()

    async def query(self) -> None:
        await asyncio.wait_for(self.rows.sent.wait(), 1)
        self.rows.sent.clear()

    def row(self, key: Any, value: Any) -> None:
        encode = self.events.serializer.serialize
        self.rows.row(encode(key), encode(value))

    async def unsubscribe(self) -> None:
        for expected in reversed(self.ids):
            request = await self.events.next()
            assert not request.subscribe
            assert request.filterId == expected
            self.events.respond(request)

    def check_idle(self) -> None:
        self.events.check_idle()
        assert not self.rows.observers
        assert not self.manager._filter_id_listener_group_map
        assert not self.manager._filter_map
        assert not self.manager._emitter.listeners(MapLifecycleEvent.TRUNCATED.value)
        assert not self.manager._gap_handlers
        assert not self.manager._worker
        assert not self.manager._callbacks
        assert not self.manager._recovery


@pytest_asyncio.fixture(params=[0, 1], ids=["v0", "v1"])
async def source(request: pytest.FixtureRequest) -> AsyncIterator[Source]:
    src = Source(request.param)
    try:
        if not request.param:
            await src.events.change(src.manager._ensure_stream())
        yield src
        src.check_idle()
    finally:
        await src.events.close()


async def test_snapshot_is_independent_and_preserves_python_equal_keys(source: Source) -> None:
    opening = source.open()
    await source.subscribe()
    source.row(True, False)
    source.row(1, 0)
    source.row("null", None)
    source.row("list", ["stored"])
    source.rows.finish()
    view = await opening
    await view.wait_ready()
    assert view.status == ViewStatus.READY
    assert await view.contains_key("null")
    assert await view.get("null") is None
    assert not await view.contains_key("absent")
    assert await view.get("absent") is None
    assert await view.get(True) is False
    assert type(await view.get(1)) is int
    snapshot = await view.snapshot()
    assert len(snapshot) == await view.size() == 4
    next(entry.value for entry in snapshot if entry.key == "list").clear()
    value = await view.get("list")
    assert value is not None
    value.append("modified")
    assert await view.get("list") == ["stored"]

    closing = asyncio.gather(view.close(), view.close())
    await source.unsubscribe()
    await closing
    assert view.status == ViewStatus.CLOSED
    assert view._worker is not None
    assert view._worker.cancelled()
    with pytest.raises(RuntimeError, match="closed"):
        await view.get(True)


@pytest.mark.parametrize("failure", ["cancel", "timeout", "error", "capacity", "gap", "truncate"])
async def test_incomplete_initial_scan_never_escapes(source: Source, failure: str) -> None:
    async with request_timeout(0.2 if failure == "timeout" else 3):
        opening = source.open(max_entries=1)
    await source.subscribe()
    source.row("a", 1)
    await asyncio.sleep(0)
    assert not opening.done()
    error: type[BaseException] = ConnectionError
    if failure == "cancel":
        opening.cancel()
        error = asyncio.CancelledError
    elif failure == "error":
        source.rows.finish(ConnectionError("lost"))
    elif failure == "capacity":
        source.row("b", 2)
        source.rows.finish()
        error = BufferError
    elif failure == "timeout":
        error = TimeoutError
    elif failure == "truncate":
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
    else:
        source.manager._disconnect()
    if failure != "gap":
        await source.unsubscribe()
    with pytest.raises(error):
        await asyncio.wait_for(opening, 1)
    source.rows.assert_closed()


@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_second_subscription_rolls_back_first(source: Source, cancel: bool) -> None:
    opening = source.open()
    first = await source.events.next()
    source.ids.append(first.filterId)
    source.events.respond(first)
    second = await source.events.next()
    if cancel:
        source.ids.append(second.filterId)
        opening.cancel()
    else:
        source.events.respond(second, fail=True)
    await source.unsubscribe()
    with pytest.raises(asyncio.CancelledError if cancel else Exception, match=None if cancel else "rejected"):
        await opening
    assert not source.rows.filters


async def test_dirty_again_while_repairing_and_gap_during_live_recheck(source: Source) -> None:
    opening = source.open(max_dirty_keys=1)
    await source.subscribe()
    source.row("a", 1)
    await source.events.event(source.ids[1])
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    source.row("a", 2)
    for _ in range(3):
        await source.events.event(source.ids[1])
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    assert not opening.done()
    source.row("a", 3)
    source.rows.finish()
    view = await opening
    assert await view.get("a") == 3
    await source.events.event(source.ids[0])
    await source.query()
    assert await view.get("a") == 3
    source.manager._disconnect()
    assert view.status == ViewStatus.FAILED
    with pytest.raises(ConnectionError):
        await view.snapshot()
    await view.close()
    assert view._worker is not None
    assert view._worker.cancelled()


async def test_dirty_capacity_is_bounded_across_an_inflight_batch(source: Source) -> None:
    opening = source.open(max_dirty_keys=1)
    await source.subscribe()
    await source.events.event(source.ids[1])
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    await source.events.event(source.ids[1], key_value="b")
    await source.unsubscribe()
    with pytest.raises(BufferError, match="Dirty"):
        await opening


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
async def test_bad_limit_fails_before_registration(source: Source, limit: Any) -> None:
    with pytest.raises(ValueError):
        await source.open(max_entries=limit)
    assert not source.rows.filters


async def test_missing_from_completed_repair_removes_entry_and_live_overflow_fails(source: Source) -> None:
    opening = source.open(max_entries=1)
    await source.subscribe()
    source.row("a", 1)
    source.rows.finish()
    view = await opening
    await source.events.event(source.ids[0])
    await source.query()
    assert await view.contains_key("a")
    source.rows.finish()
    async with asyncio.timeout(1):
        while await view.size():
            await asyncio.sleep(0)
    assert not await view.contains_key("a")
    for key in ("a", "b"):
        await source.events.event(source.ids[1], key_value=key)
        await source.query()
        source.row(key, 2)
        source.rows.finish()
        if key == "a":
            async with asyncio.timeout(1):
                while not await view.size():
                    await asyncio.sleep(0)
    await source.unsubscribe()
    assert view.status == ViewStatus.FAILED
    with pytest.raises(BufferError):
        await view.size()
    await view.close()


async def test_cancel_during_recheck_discards_partial_answers(source: Source) -> None:
    opening = source.open()
    await source.subscribe()
    await source.events.event(source.ids[1])
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    source.row("a", 4)
    opening.cancel()
    await source.unsubscribe()
    with pytest.raises(asyncio.CancelledError):
        await opening
    assert not source.rows.observers


@pytest.mark.parametrize("reject", [False, True])
async def test_close_forgets_both_groups_even_when_unsubscribe_fails(source: Source, reject: bool) -> None:
    opening = source.open()
    await source.subscribe()
    source.rows.finish()
    view = await opening
    closing = asyncio.create_task(view.close())
    request = await source.events.next()
    assert request.filterId == source.ids[1]
    assert not request.subscribe
    if reject:
        source.events.respond(request, fail=True)
    else:
        source.manager._disconnect()
    await asyncio.wait_for(closing, 1)
    assert view.status == ViewStatus.CLOSED
    assert not source.manager._ready.is_set()
    assert not source.manager._filter_map
    source.manager._disconnect()


async def test_invalid_event_key_fails_only_the_view(source: Source) -> None:
    from coherence.messages_pb2 import MapEventResponse

    opening = source.open()
    await source.subscribe()
    source.rows.finish()
    view = await opening
    await source.manager._deliver(MapEventResponse(id=1, key=b"", filterIds=[source.ids[1]]))
    await source.unsubscribe()
    assert view.status == ViewStatus.FAILED
    assert source.manager._ready.is_set()
    with pytest.raises(ValueError):
        await view.wait_ready()
    await view.close()


async def test_chunked_repair_preserves_redirtied_keys_across_requests(source: Source) -> None:
    opening = source.open()
    await source.subscribe()
    for index in range(257):
        await source.events.event(source.ids[1], key_value=str(index))
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    source.row("0", 1)
    source.rows.finish()
    await source.query()
    assert not opening.done()
    # A second write to a key from chunk one must invalidate its staged answer.
    await source.events.event(source.ids[1], key_value="0")
    await asyncio.sleep(0)
    source.row("256", 2)
    source.rows.finish()
    await source.query()
    assert not opening.done()
    source.row("0", 3)
    source.rows.finish()
    view = await opening
    assert await view.size() == 2
    assert await view.get("0") == 3
    assert await view.get("256") == 2
    assert len(source.rows.filters) == 4
    closing = asyncio.create_task(view.close())
    await source.unsubscribe()
    await closing


async def test_cancelling_close_keeps_cleanup_alive_and_propagates_cancellation(source: Source) -> None:
    opening = source.open()
    await source.subscribe()
    source.rows.finish()
    view = await opening
    closing = asyncio.create_task(view.close())
    upsert = await source.events.next()
    assert not upsert.subscribe
    assert upsert.filterId == source.ids.pop()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    source.events.respond(upsert)
    await source.unsubscribe()
    await view.close()
    assert view._worker is not None
    assert view._worker.cancelled()
