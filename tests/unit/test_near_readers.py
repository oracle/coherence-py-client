# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent fronts on a shared source, including reads at lifetime boundaries."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from coherence import CacheOptions, NearCacheOptions, NearReader, PofFrame
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.entry import MapEntry
from coherence.event import MapListener
from coherence.messages_pb2 import MapEventResponse
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_near_invalidation import notify, session

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def parent(request: Any) -> AsyncIterator[Any]:
    cache = request.param("reader", session(), JSONSerializer())
    manager = cache._events_manager
    manager._send = AsyncMock()
    await cache._post_create()
    try:
        yield cache
    finally:
        await cache.release()
        assert not manager._filter_map
        assert not manager._gap_handlers
        assert not cache._readers.active


async def test_separate_limits_and_subscriptions(parent: Any) -> None:
    manager = parent._events_manager
    with pytest.raises(ValueError, match="invalidate"):
        await parent.near(NearCacheOptions(high_units=1))
    with pytest.raises(ValueError, match="encoded"):
        await parent.near(NearCacheOptions(mode="invalidate", encoded=True, high_units=1))
    manager._send.assert_not_called()
    parent._get_remote = AsyncMock(side_effect=lambda k, d: {"items": [k]})
    async with await parent.near(NearCacheOptions(mode="invalidate", high_units=1)) as first:
        assert isinstance(first, NearReader)
        second = await parent.near()
        manager._send.assert_awaited_once()
        assert parent.near_cache_stats is None
        original = await first.get("a")
        original["items"].clear()
        assert (await first.get("a"))["items"] == ["a"]
        assert second.stats.size == 0
        for key in ("a", "b"):
            assert await second.get(key) == {"items": [key]}
        assert await first.get("b") == {"items": ["b"]}
        assert first.stats.size == 1
        assert second.stats.size == 2
        assert await parent.get("a") == {"items": ["a"]}
        assert parent._get_remote.await_count == 5
    await first.close()
    assert first.closed
    assert first.stats.size == 0
    assert first.stats.hits == 1
    assert not second.closed
    assert second.stats.size == 2
    manager._send.assert_awaited_once()
    await notify(parent, "a")
    assert second.stats.size == second.stats.invalidations == 1
    with pytest.raises(RuntimeError, match="closed"):
        await first.get("a")
    await asyncio.gather(second.close(), second.close())
    assert manager._send.await_count == 2
    assert not manager._filter_map
    assert not manager._gap_handlers
    assert parent.active


async def test_shared_downgrade_bypasses_until_ack(parent: Any) -> None:
    parent._get_remote = AsyncMock(return_value="before")
    public: MapListener[str, str] = MapListener()
    await parent.add_map_listener(public)
    reader = await parent.near()
    assert await reader.get("a") == "before"
    held, resume = asyncio.Event(), asyncio.Event()

    async def send(group: Any, subscribe: bool) -> None:
        if subscribe:
            held.set()
            await resume.wait()

    parent._events_manager._send.side_effect = send
    transition = asyncio.create_task(parent.remove_map_listener(public))
    await asyncio.wait_for(held.wait(), 1)
    try:
        parent._get_remote.return_value = "during"
        assert await reader.get("a") == "during"
        assert reader.stats.bypasses == 1
        assert reader.stats.size == 0
    finally:
        resume.set()
        await transition
    parent._get_remote.return_value = "after"
    assert await reader.get("a") == await reader.get("a") == "after"
    assert reader.stats.hits == 1


@pytest.mark.parametrize("listener_free", [False, True])
async def test_readers_opened_during_overlapping_writes(parent: Any, listener_free: bool) -> None:
    options = NearCacheOptions(mode="none", high_units=3, ttl=60000) if listener_free else None
    parent._get_remote = AsyncMock(return_value="old")
    reader = await parent.near(options)
    for key in ("a", "b"):
        await reader.get(key)
    started: asyncio.Queue[None] = asyncio.Queue()

    async def hold(request: Any) -> None:
        started.put_nowait(None)
        await asyncio.Event().wait()

    if isinstance(parent, NamedCacheClientV1):
        parent._stream_handler.send_proxy_request = hold
    else:
        parent._client_stub.putAll = hold
    changes = {"a": "new"}
    first = asyncio.create_task(parent.put_all(changes))
    await asyncio.wait_for(started.get(), 1)
    second = asyncio.create_task(parent.put_all(changes))
    await asyncio.wait_for(started.get(), 1)
    changes.clear()
    late = await parent.near(options)
    # A newer, unrelated write may settle before or after the original pair.
    newer = asyncio.create_task(parent.put_all({"c": "newer"}))
    await asyncio.wait_for(started.get(), 1)
    subsequent = asyncio.create_task(parent.put_all({"d": "later"}))
    await asyncio.wait_for(started.get(), 1)
    newer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await newer
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await reader.get("a") == await reader.get("b") == await late.get("a") == "old"
    assert (reader.stats.bypasses, reader.stats.hits, reader.stats.invalidations) == (1, 1, 1)
    assert late.stats.bypasses == 1
    assert late.stats.size == 0
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    parent._get_remote.return_value = "new"
    assert await reader.get("a") == await late.get("a") == "new"
    assert late.stats.size == 1
    assert reader.stats.size == 2
    assert await late.get("d") == "new"
    assert late.stats.bypasses == 2
    assert not parent._readers._joining
    subsequent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await subsequent
    assert parent._readers._writes == 0


async def test_close_retires_owner_and_joiner_only(parent: Any) -> None:
    held = asyncio.Event()

    async def load(k: Any, d: Any) -> str:
        if not held.is_set():
            held.set()
            await asyncio.Event().wait()
        return "other"

    parent._get_remote = AsyncMock(side_effect=load)
    first, second = await parent.near(), await parent.near()
    owner = asyncio.create_task(first.get("a"))
    await asyncio.wait_for(held.wait(), 1)
    joined = asyncio.create_task(first.get("a"))
    assert await second.get("a") == "other"
    await first.close()
    results = await asyncio.wait_for(asyncio.gather(owner, joined, return_exceptions=True), 1)
    assert all(isinstance(r, RuntimeError) and "closed" in str(r) for r in results)
    assert not first._pending
    assert not first._front._active
    assert not first._front._fills
    assert await second.get("a") == "other"
    assert second.stats.hits == 1
    assert parent._get_remote.await_count == 2
    await parent.release()
    assert second.closed
    assert second.stats.size == 0


async def test_old_bulk_result_does_not_refill_after_change(parent: Any) -> None:
    held, resume = asyncio.Event(), asyncio.Event()

    async def rows() -> AsyncIterator[MapEntry[str, str]]:
        yield MapEntry("a", "old")
        yield MapEntry("b", "stable")
        held.set()
        await resume.wait()

    parent._get_all_remote = AsyncMock(return_value=rows())
    parent._get_remote = AsyncMock(return_value="new")
    reader = await parent.near()
    task = asyncio.create_task(reader.get_all({"a", "b"}))
    await asyncio.wait_for(held.wait(), 1)
    await notify(parent, "a")
    assert await reader.get("a") == "new"
    resume.set()
    assert {e.key: e.value async for e in await task} == {"a": "old", "b": "stable"}
    assert await reader.get("a") == "new"
    assert await reader.get("b") == "stable"
    assert reader.stats.hits == 2
    await notify(parent, "a", broken=True)
    assert reader.stats.size == 0
    assert await reader.get("b") == "new"
    assert reader.stats.bypasses == 1


async def test_cancellation_and_failed_creation(parent: Any) -> None:
    manager = parent._events_manager
    manager._send.side_effect = RuntimeError("no ACK")
    with pytest.raises(RuntimeError, match="no ACK"):
        await parent.near()
    assert not manager._filter_map
    assert not manager._gap_handlers
    manager._send.side_effect = None
    held = asyncio.Event()

    async def load(key: Any, default: Any) -> None:
        held.set()
        await asyncio.Event().wait()

    parent._get_remote = AsyncMock(side_effect=load)
    reader = await parent.near()
    task = asyncio.create_task(reader.get("a"))
    await asyncio.wait_for(held.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not reader.closed
    assert reader.stats.size == 0
    assert not reader._front._active
    manager._send.side_effect = RuntimeError("failed unsubscribe")
    await reader.close()
    assert reader.closed
    assert not manager._filter_map
    assert not manager._gap_handlers


@pytest.mark.parametrize("client", [NamedCacheClient, NamedCacheClientV1])
async def test_framed_unknown_and_null_share_coverage_with_parent(client: Any) -> None:
    owner = session()
    owner.format = "pof"
    cache = client(
        "reader",
        owner,
        PofSerializer(),
        CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units=4)),
    )
    cache._events_manager._send = AsyncMock()
    cache._get_remote = AsyncMock(return_value="typed")
    await cache._post_create()
    raw = cache.encoded()
    opaque = PofFrame(bytes.fromhex("15939c010040"))
    null = PofFrame(bytes.fromhex("1564"))
    raw._get_remote = AsyncMock(side_effect=[opaque, null, None])
    try:
        front = await raw.near(NearCacheOptions(mode="invalidate", high_units_memory=16))
        assert await front.get("a") == opaque
        assert await front.get("b") == null
        assert await front.get("a") == opaque
        assert await front.get("b") == null
        assert front.stats.bytes == 16
        assert front.stats.hits == 2
        assert cache.near_cache_stats.size == 0
        assert await cache.get("a") == "typed"
        await notify(cache, "a")
        assert cache.near_cache_stats.size == 0
        assert front.stats.bytes == 6
        await front.close()
        assert len(cache._events_manager._filter_map) == 1
        assert await cache.get("a") == "typed"
        assert cache.near_cache_stats.misses == 2
    finally:
        await cache.release()


async def test_cancellation_while_subscribing_and_unsubscribing(parent: Any) -> None:
    manager = parent._events_manager
    held, resume = asyncio.Event(), asyncio.Event()

    async def hold_add(group: Any, subscribe: bool) -> None:
        if subscribe:
            held.set()
            await resume.wait()

    manager._send.side_effect = hold_add
    opening = asyncio.create_task(parent.near())
    await asyncio.wait_for(held.wait(), 1)
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    assert not manager._filter_map
    assert not parent._readers.active
    assert not manager._gap_handlers
    assert [c.args[1] for c in manager._send.await_args_list] == [True, False]

    manager._send.side_effect = None
    reader = await parent.near()
    held.clear()

    async def hold_remove(group: Any, subscribe: bool) -> None:
        assert not subscribe
        held.set()
        await resume.wait()

    manager._send.side_effect = hold_remove
    closing = asyncio.create_task(reader.close())
    await asyncio.wait_for(held.wait(), 1)
    assert reader.closed
    assert not parent._readers.active
    assert not manager._gap_handlers
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    resume.set()
    await asyncio.wait_for(reader.close(), 1)
    assert not manager._filter_map
    assert manager._send.await_count == 4


@pytest.mark.parametrize("listener_free", [False, True])
async def test_session_shutdown_retires_pending_reader(parent: Any, listener_free: bool) -> None:
    options = NearCacheOptions(mode="none", high_units=2, ttl=256) if listener_free else None
    held = asyncio.Event()

    async def load(key: Any, default: Any) -> None:
        held.set()
        await asyncio.Event().wait()

    parent._get_remote = AsyncMock(side_effect=load)
    reader = await parent.near(options)
    pending = asyncio.create_task(reader.get("a"))
    await asyncio.wait_for(held.wait(), 1)
    parent.session.closed = True
    await parent.release()
    with pytest.raises(RuntimeError, match="closed"):
        await asyncio.wait_for(pending, 1)
    assert reader.closed
    assert reader.stats.size == 0
    assert not reader._pending
    await reader.close()


async def test_caller_default_distinguishes_absence_from_mapped_null(parent: Any) -> None:
    parent._get_remote = AsyncMock(side_effect=lambda key, default: default if key == "absent" else None)
    async with await parent.near() as reader:
        for default in (False, object()):
            assert await reader.get_or_default("absent", default) is default
            assert await reader.get_or_default("null", default) is None
        assert reader.stats.size == 0
        assert reader.stats.hits == 0
        assert reader.stats.misses == 4
        assert parent._get_remote.await_count == 4


async def test_listener_free_limits(parent: Any) -> None:
    invalid: list[dict[str, Any]] = [
        {"high_units": 1},
        {"ttl": 0, "high_units": 1},
        {"ttl": 255, "high_units": 1},
        {"ttl": float("inf"), "high_units": 1},
        {"ttl": 300},
        {"ttl": 256, "high_units": False},
        {"ttl": 256, "high_units_memory": float("inf")},
        {"ttl": 256, "high_units": 1, "high_units_memory": 1},
    ]
    for args in invalid:
        with pytest.raises(ValueError):
            NearCacheOptions(mode="none", **args)
    with pytest.raises(ValueError, match="independent"):
        CacheOptions(near_cache_options=NearCacheOptions(mode="none", high_units=1, ttl=300))
    with pytest.raises(ValueError):
        NearCacheOptions(mode="logical", high_units=1, ttl=300)  # type: ignore[arg-type]
    parent._get_remote = AsyncMock(return_value="x")
    async with await parent.near(NearCacheOptions(mode="none", high_units_memory=1, ttl=256)) as reader:
        assert await reader.get("key") == "x"
        assert not reader.stats.size and not reader._front._deadlines
    parent._events_manager._send.assert_not_called()


async def test_listener_free_deadline(parent: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000
    monkeypatch.setattr("coherence._near.monotonic_ns", lambda: now)
    options = NearCacheOptions(mode="none", high_units=1, ttl=256)

    async def get(key: str, default: Any) -> Any:
        nonlocal now
        now += 100_000_000
        return {"key": key}

    parent._get_remote = AsyncMock(side_effect=get)
    async with await parent.near(options) as reader:
        first = await reader.get("a")
        first["key"] = "modified"
        now += 155_999_999
        assert await reader.get("a") == {"key": "a"}
        assert reader.stats.hits == 1
        now += 1
        assert await reader.get("a") == {"key": "a"}
        assert reader.stats.num_expired == 1 and parent._get_remote.await_count == 2
        assert await reader.get("b") == {"key": "b"}
        assert reader.stats.size == len(reader._front._deadlines) == 1
        assert await reader.get("a") == {"key": "a"}
        assert parent._get_remote.await_count == 4
        assert not parent._events_manager._key_map and not parent._events_manager._filter_map
    assert not reader._front._deadlines and not reader.stats.bytes
    parent._events_manager._send.assert_not_called()


async def test_listener_free_late_join_and_slow_bulk(parent: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1
    monkeypatch.setattr("coherence._near.monotonic_ns", lambda: now)
    held, resume = asyncio.Event(), asyncio.Event()

    async def get(key: str, default: Any) -> str:
        if not held.is_set():
            held.set()
            await resume.wait()
            return "old"
        return "new"

    async def rows() -> AsyncIterator[MapEntry[str, str]]:
        nonlocal now
        yield MapEntry("b", "old")
        now += 256_000_000
        yield MapEntry("c", "old")

    parent._get_remote = AsyncMock(side_effect=get)
    parent._get_all_remote = AsyncMock(return_value=rows())
    opts = NearCacheOptions(mode="none", ttl=256, high_units=4)
    async with asyncio.timeout(3), await parent.near(opts) as reader:
        first = asyncio.create_task(reader.get("a"))
        await held.wait()
        second = asyncio.create_task(reader.get("a"))
        await asyncio.sleep(0)
        now += 256_000_000
        resume.set()
        assert await first == "old" and await second == "new"
        assert reader.stats.hits == 0 and reader.stats.puts == 1
        assert {e.key: e.value async for e in await reader.get_all({"b", "c"})} == {"b": "old", "c": "old"}
        assert reader.stats.puts == 1
        assert await reader.get("b") == "new"
        assert reader.stats.size == 1 and reader.stats.hits == 0


@pytest.mark.parametrize("expired", [False, True])
async def test_ambiguous_synthetic_delete_invalidates(parent: Any, expired: bool) -> None:
    parent._get_remote = AsyncMock(side_effect=["original", "reinserted"])
    async with await parent.near() as reader:
        assert await reader.get("a") == "original"
        manager = parent._events_manager
        (fid,) = manager._filter_id_listener_group_map
        frame = parent._serializer.serialize_key("a")
        if isinstance(parent, NamedCacheClientV1):
            event: Any = MapEventMessage(id=3, key=frame, synthetic=True, expired=expired, filterIds=[fid])
        else:
            event = MapEventResponse(id=3, key=frame, synthetic=True, filterIds=[fid])
        await manager._deliver(event)
        assert reader.stats.invalidations == 1 and not reader.stats.size
        assert await reader.get("a") == "reinserted"


async def test_listener_free_gap_revokes_outstanding_rows(parent: Any) -> None:
    held, resume = asyncio.Event(), asyncio.Event()

    async def rows() -> AsyncIterator[MapEntry[str, str]]:
        yield MapEntry("a", "old")
        held.set()
        await resume.wait()

    parent._get_all_remote = AsyncMock(return_value=rows())
    parent._get_remote = AsyncMock(return_value="new")
    manager = parent._events_manager
    opts = NearCacheOptions(mode="none", ttl=60000, high_units=2)
    async with asyncio.timeout(2), await parent.near(opts) as reader:
        pending = asyncio.create_task(reader.get_all({"a"}))
        await held.wait()
        manager._ready.clear()
        for reset in tuple(manager._gap_handlers):
            reset()
        bypass = asyncio.create_task(reader.get("b"))
        await asyncio.sleep(0)
        manager._ready.set()
        resume.set()
        assert [row.value async for row in await pending] == ["old"]
        assert await bypass == "new"
        assert not reader.stats.size and reader.stats.bypasses == 1
        assert await reader.get("a") == await reader.get("a") == "new"
        assert reader.stats.hits == 1
