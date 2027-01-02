# Copyright (c) 2026, 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Drive subscription acknowledgements independently of the query stream."""

import asyncio
from types import MethodType
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from pymitter import EventEmitter

from coherence import CacheView, Extractors, Filters, NamedMap, ProjectedView, ViewStatus, pof, request_timeout
from coherence.event import MapLifecycleEvent
from coherence.filter import MapEventFilter
from coherence.proxy_service_messages_v1_pb2 import ProxyResponse
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.pof_types import Key, register_key
from tests.unit.test_repair import Transport
from tests.unit.test_subscriptions import Wire

pytestmark = pytest.mark.asyncio


class Source:
    def __init__(self, version: int, serializer: Serializer | None = None):
        self.events = Wire(version, serializer)
        self.manager = self.events.manager
        self.manager._emitter = EventEmitter()
        self.rows = Transport(version, self.events.serializer)
        self.cache = self.rows.cache
        self.cache._events_manager = self.manager
        self.cache._view_write = MethodType(NamedMap._view_write, self.cache)
        self.cache._view_invoke_all = MethodType(NamedMap._view_invoke_all, self.cache)
        self.ids: list[int] = []

    def open(self, **limits: Any) -> asyncio.Task[CacheView[Any, Any]]:
        return asyncio.create_task(NamedMap.view(self.cache, Filters.always(), **limits))

    async def ready(self, **options: Any) -> CacheView[Any, Any]:
        opening = self.open(**options)
        await self.subscribe()
        self.row("a", 1)
        self.rows.finish()
        return await opening

    async def close_view(self, view: CacheView[Any, Any] | ProjectedView[Any, Any, Any]) -> None:
        closing = asyncio.create_task(view.close())
        await self.unsubscribe()
        await asyncio.wait_for(closing, 1)
        assert view._operation is None
        assert view._worker is not None
        assert view._worker.done()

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
    assert view.status == ViewStatus.RECOVERING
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


async def test_recovery_waits_for_both_acks_and_dirty_repair(source: Source) -> None:
    view = await source.ready()
    original = view.metrics
    manager = source.manager
    wire = source.events
    manager._disconnect()
    assert not view.ready
    assert not view.metrics.resident_entries
    assert not view.metrics.resident_bytes
    waiting = asyncio.create_task(view.wait_ready())
    abandon = asyncio.create_task(view.wait_ready())
    await asyncio.sleep(0)
    abandon.cancel()
    with pytest.raises(asyncio.CancelledError):
        await abandon
    for read in (view.snapshot(), view.size(), view.get("a"), view.contains_key("a")):
        with pytest.raises(ConnectionError, match="recovering"):
            await read
    if wire.version:
        wire.session.format = "json"
        wire.cache._ensure_cache = AsyncMock()
        wire.handler._proxy_stub = MagicMock()
        wire.handler._proxy_stub.subChannel.return_value = MagicMock(write=wire.write, read=wire.inbox.get)
    restoring = asyncio.create_task(manager._reconnect())
    if wire.version:
        init = await asyncio.wait_for(wire.writes.get(), 1)
        reply = ProxyResponse(id=init.id)
        reply.init.protocolVersion = 1
        wire.inbox.put_nowait(reply)
    else:
        wire.respond(await wire.next())
    for index, fid in enumerate(source.ids):
        request = await wire.next()
        assert request.filterId == fid
        assert request.lite == (index == 0)
        assert not source.rows.sent.is_set()
        assert not waiting.done()
        wire.respond(request)
    await restoring
    await source.query()
    source.row("a", 2)
    await wire.event(source.ids[1])
    await asyncio.sleep(0)
    source.rows.finish()
    await source.query()
    assert not waiting.done()
    assert view.metrics.pending_keys == 1
    assert view.metrics.resync_count == 0
    source.row("a", 3)
    source.rows.finish()
    await asyncio.wait_for(waiting, 1)
    metrics = view.metrics
    assert metrics.generation == original.generation + 1
    assert original.resync_count == 0
    assert metrics.resync_count == 1
    assert metrics.last_error == "View subscription interrupted"
    assert metrics.resident_entries == 1
    assert metrics.pending_keys == metrics.pending_bytes == 0
    assert metrics.queue_high_water == 1
    assert await view.get("a") == 3
    await source.close_view(view)


async def test_truncate_during_reload_discards_stale_results(source: Source) -> None:
    view = await source.ready()
    old = await view.snapshot()
    for _ in range(2):
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        assert not view.ready
        await source.query()
        assert view.metrics.resync_count == 0
    source.row("new", 99)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert view.metrics.resync_count == 1
    assert await view.get("new") == 99
    assert not await view.contains_key("a")
    assert old[0].value == 1
    await source.close_view(view)


async def test_periodic_reload_finds_silent_loss_and_stops_on_close(source: Source) -> None:
    view = await source.ready(verify_interval_seconds=0.1)
    await source.query()
    assert not view.ready
    source.row("a", 2)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("a") == 2
    assert view.metrics.resync_count == 1
    assert view.metrics.last_error is None
    await source.close_view(view)


async def test_failed_live_batch_and_failed_reload_count_once(source: Source) -> None:
    view = await source.ready()
    await source.events.event(source.ids[1])
    await source.query()
    source.row("a", 2)
    source.rows.finish(ConnectionError("repair failed"))
    await source.query()
    assert not view.ready
    source.rows.finish(ConnectionError("reload failed"))
    await source.query()
    assert view.metrics.resync_count == 0
    source.row("b", 3)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert view.metrics.last_error == "reload failed"
    assert view.metrics.resync_count == 1
    assert await view.get("b") == 3
    assert not await view.contains_key("a")
    await source.close_view(view)


async def test_pending_budget_counts_duplicates_once_and_staged_rows(source: Source) -> None:
    encode = source.events.serializer.serialize
    key_size = len(encode("a"))
    size = key_size + len(encode(1))
    view = await source.ready(max_pending_bytes=key_size + size)
    assert view.metrics.resident_bytes == size
    for _ in range(4):
        await source.events.event(source.ids[1])
    await source.query()
    assert view.metrics.pending_keys == 1
    assert view.metrics.pending_bytes == key_size
    source.row("a", 1234)  # The oversized row aborts consumption before completion.
    await source.query()
    assert not view.ready
    assert view.metrics.last_error == "Pending view byte limit exceeded"
    source.row("a", 1234)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert view.metrics.resident_bytes == key_size + len(encode(1234))
    assert view.metrics.pending_bytes == 0
    assert view.metrics.resync_count == 1
    await source.close_view(view)


async def test_resident_byte_overflow_never_publishes_partial_image(source: Source) -> None:
    view = await source.ready(max_bytes=6)
    source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
    await source.query()
    source.row("a", 12345)
    source.rows.finish()
    await source.unsubscribe()
    with pytest.raises(BufferError, match="byte limit"):
        await view.wait_ready()
    assert view.status == ViewStatus.FAILED
    assert view.metrics.resident_entries == 0
    assert view.metrics.resync_count == 0
    await view.close()


async def test_recovery_has_one_deadline_while_disconnected(source: Source) -> None:
    view = await source.ready(recovery_timeout_seconds=0.1)
    source.manager._disconnect()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(1):
            await view.wait_ready()
    assert view.status == ViewStatus.FAILED
    assert view.metrics.resync_count == 0
    await view.close()


async def test_release_while_disconnected_is_terminal(source: Source) -> None:
    view = await source.ready()
    source.manager._disconnect()
    waiter = asyncio.create_task(view.wait_ready())
    await asyncio.sleep(0)
    source.manager._close()
    with pytest.raises(RuntimeError, match="closed"):
        await asyncio.wait_for(waiter, 1)
    assert view.status == ViewStatus.CLOSED
    await view.close()


async def test_prolonged_churn_exhausts_bounded_recovery(source: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CacheView, "_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(CacheView, "_MAX_ROUNDS", 1)
    view = await source.ready()
    await source.events.event(source.ids[1])
    for attempt in range(3):
        if attempt:
            await source.query()
            await source.events.event(source.ids[1])
            await asyncio.sleep(0)
            source.rows.finish()
        await source.query()
        await source.events.event(source.ids[1])
        await asyncio.sleep(0)
        source.rows.finish()
    await source.unsubscribe()
    assert view.status == ViewStatus.FAILED
    with pytest.raises(ConnectionError, match="exhausted.*sustained changes"):
        await view.wait_ready()
    assert view.metrics.resync_count == 0
    await view.close()


@pytest.mark.parametrize(
    "options",
    [
        {"verify_interval_seconds": float("nan")},
        {"verify_interval_seconds": -1},
        {"recovery_timeout_seconds": float("inf")},
        {"recovery_timeout_seconds": 0},
        {"max_bytes": False},
        {"max_pending_bytes": 0},
    ],
)
async def test_invalid_recovery_limits_fail_before_subscribing(source: Source, options: Any) -> None:
    with pytest.raises(ValueError):
        await source.open(**options)


async def test_live_chunk_rechecks_keep_committed_value_and_bytes(source: Source) -> None:
    view = await source.ready()
    before = view.metrics
    for key in ["a", *map(str, range(256))]:
        await source.events.event(source.ids[1], key_value=key)
    await source.query()
    source.row("a", 12345)
    source.rows.finish()
    await source.query()
    for _ in range(3):
        await source.events.event(source.ids[0])
    await asyncio.sleep(0)
    assert view.metrics.pending_keys == 257
    assert view.metrics.queue_high_water == 257
    assert view.metrics.resident_bytes == before.resident_bytes
    assert await view.get("a") == 1
    source.row("255", 2)
    source.rows.finish()
    await source.query()
    assert view.metrics.pending_keys == 1
    # Clean keys publish together once every chunk succeeds. Only "a" needs a new answer.
    assert await view.get("255") == 2
    assert view.metrics.resident_bytes == before.resident_bytes * 2 + 2
    assert await view.get("a") == 1
    # A delayed delete must not evict an entry that has already been reinserted.
    source.row("a", 345)
    source.rows.finish()
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)
    assert await view.get("a") == 345
    assert await view.get("255") == 2
    assert view.metrics.resync_count == 0
    assert view.metrics.pending_bytes == 0
    assert view.metrics.resident_bytes == before.resident_bytes * 2 + 4
    await source.close_view(view)


async def test_new_key_overflow_recovers_without_eviction(source: Source) -> None:
    view = await source.ready(max_dirty_keys=1)
    await source.events.event(source.ids[0])
    await source.query()
    await source.events.event(source.ids[1], key_value="b")
    await source.query()
    assert view.status == ViewStatus.RECOVERING
    assert view.metrics.last_error == "Dirty key limit exceeded"
    source.row("a", 2)
    source.row("b", 3)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert view.metrics.queue_high_water == 1
    assert await view.size() == 2
    await source.close_view(view)


async def test_live_request_timeout_rebuilds_and_releases_route(source: Source) -> None:
    view = await source.ready()
    source.events.session.options.request_timeout_seconds = 0.15
    await source.events.event(source.ids[1])
    await source.query()
    await source.query()
    assert view.status == ViewStatus.RECOVERING
    assert view.metrics.last_error == "Live view repair timed out"
    source.row("a", 4)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("a") == 4
    assert view.metrics.resync_count == 1
    await source.close_view(view)


async def test_failed_last_chunk_withdraws_without_applying_first_chunk(source: Source) -> None:
    view = await source.ready()
    for key in ["a", *map(str, range(256))]:
        await source.events.event(source.ids[1], key_value=key)
    await source.query()
    source.row("a", 2)
    source.rows.finish()
    await source.query()
    assert await view.get("a") == 1
    source.rows.finish(ConnectionError("last chunk lost"))
    await source.query()
    assert not view.ready
    assert view.metrics.resident_bytes == 0
    assert view.metrics.last_error == "last chunk lost"
    with pytest.raises(ConnectionError, match="recovering"):
        await view.get("a")
    source.row("b", 3)
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 1)
    assert await view.get("b") == 3
    assert not await view.contains_key("a")
    await source.close_view(view)


async def test_batch_at_capacity_counts_removals_before_insertions(source: Source) -> None:
    view = await source.ready(max_entries=1, max_bytes=6)
    await source.events.event(source.ids[1], key_value="b")
    await source.events.event(source.ids[0])
    await source.query()
    source.row("b", 2)
    source.rows.finish()
    async with asyncio.timeout(1):
        while view.metrics.pending_keys:
            await asyncio.sleep(0)
    assert await view.get("b") == 2
    assert not await view.contains_key("a")
    assert view.metrics.resident_entries == 1
    assert view.metrics.resident_bytes == 6
    assert view.metrics.resync_count == 0
    await source.close_view(view)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("serializer", [JSONSerializer(), PofSerializer()])
async def test_frozen_predicate_on_every_request(version: int, serializer: Serializer) -> None:
    source = Source(version, serializer)
    terms = {str(i) for i in range(64)}
    clauses = [
        Filters.like(Extractors.key(), "a!_%", "!", True),
        Filters.regex("name", "A.*"),
        Filters.present(),
        Filters.contains("tags", "1"),
        Filters.contains_any("tags", terms),
        Filters.contains_all("tags", terms),
    ]
    if version == 0:
        await source.events.change(source.manager._ensure_stream())
    if serializer.format == "pof":
        clauses.append(Filters.equals(Extractors.pof(0, str), "Ada"))
    predicate = Filters.any(clauses)
    encode = serializer.serialize_control
    subscriptions = [encode(MapEventFilter(mask, predicate)) for mask in (0x14, 0x29)]
    scan = encode(predicate, query=True)
    restricted = encode(Filters.for_keys(predicate, ["a"]), query=True)
    try:
        opening = asyncio.create_task(NamedMap.view(source.cache, predicate))
        for index, expected in enumerate(subscriptions):
            request = await source.events.next()
            assert request.lite == (index == 0)
            assert request.filter == expected
            # Mutate both the filter tree and a shared operand before acknowledging the first request.
            clauses.clear()
            terms.clear()
            source.ids.append(request.filterId)
            source.events.respond(request)
        await source.query()
        assert source.rows.filters == [scan]
        await source.events.event(source.ids[1])
        await asyncio.sleep(0)
        source.rows.finish()
        await source.query()
        assert source.rows.filters == [scan, restricted]
        source.rows.finish()
        await source.close_view(await opening)
        source.check_idle()
    finally:
        await source.events.close()


async def test_invalid_nested_view_rejected_before_subscribing(source: Source) -> None:
    for invalid in (
        Filters.event(Filters.present()),
        Filters.for_keys(Filters.present(), ["a"]),
        Filters.regex(Extractors.key("user.run()"), ".*"),
    ):
        with pytest.raises(ValueError, match="Unsupported view"):
            await NamedMap.view(source.cache, Filters.any([Filters.present(), invalid]))
    with pytest.raises(TypeError, match="requires a POF session"):
        await NamedMap.view(source.cache, Filters.equals(Extractors.pof(0, str), "Ada"))
    assert not source.rows.filters
    source.check_idle()


@pytest.mark.parametrize("version", [0, 1])
async def test_pof_live_repair_rechecks_registered_key_changed_during_second_chunk(version: int) -> None:
    context = pof.PofContext()
    register_key(context)
    serializer = PofSerializer(context)
    source = Source(version, serializer)
    key = Key(2**53 + 1, "west")
    keys: list[Any] = [key, *(pof.Int16(n) for n in range(256))]

    def restricted(batch: list[Any]) -> bytes:
        return serializer.serialize_control(Filters.for_keys(Filters.always(), batch), query=True)

    try:
        if not version:
            await source.events.change(source.manager._ensure_stream())
        opening = source.open()
        await source.subscribe()
        source.row(key, "original")
        source.rows.finish()
        view = await opening
        before = view.metrics.resident_bytes
        for item in keys:
            await source.events.event(source.ids[1], key_value=item)
        await source.query()
        assert source.rows.filters[-1] == restricted(keys[:256])
        source.row(key, "stale")
        source.rows.finish()
        await source.query()
        assert source.rows.filters[-1] == restricted(keys[256:])
        await source.events.event(source.ids[1], key_value=key)
        await asyncio.sleep(0)
        assert view.metrics.pending_keys == 257
        assert await view.get(key) == "original"
        assert view.metrics.resident_bytes == before
        source.row(keys[-1], "other")
        source.rows.finish()
        await source.query()
        assert source.rows.filters[-1] == restricted([key])
        assert view.metrics.pending_keys == 1
        assert await view.get(key) == "original"
        assert await view.get(keys[-1]) == "other"
        source.row(key, "fresh")
        source.rows.finish()
        async with asyncio.timeout(1):
            while view.metrics.pending_keys:
                await asyncio.sleep(0)
        assert await view.get(key) == "fresh"
        assert view.metrics.resync_count == 0
        await source.close_view(view)
        source.check_idle()
    finally:
        await source.events.close()
