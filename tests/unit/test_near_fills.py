# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Hold backing replies while events, concurrent reads and writes proceed."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from coherence import request_timeout
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.entry import MapEntry
from coherence.processor import Processors
from tests.unit import test_near_lifecycle
from tests.unit.test_near_lifecycle import reply

pytestmark = pytest.mark.asyncio
front = test_near_lifecycle.front


async def event(cache: Any, key: str, value: Any, *, expired: bool = False) -> None:
    manager = cache._events_manager
    (fid,) = manager._filter_id_listener_group_map
    encode = cache._serializer.serialize
    await manager._deliver(
        MapEventMessage(
            id=3 if value is None else 2,
            key=encode(key),
            newValue=b"" if value is None else encode(value),
            filterIds=[fid],
            expired=expired,
            synthetic=expired,
        )
    )


def delayed(value: Any) -> tuple[Any, asyncio.Event, asyncio.Event]:
    started, resume = asyncio.Event(), asyncio.Event()

    async def dispatch(handler: Any) -> None:
        started.set()
        await resume.wait()

    request = reply(value)
    request.dispatch.side_effect = dispatch
    return request, started, resume


@pytest.mark.parametrize("change", ["update", "delete", "expiry"])
async def test_absent_event_revokes_late_miss(front: Any, change: str) -> None:
    old, started, resume = delayed(10)
    front._request_factory.get_request = MagicMock(side_effect=[old, reply(11)])
    task = asyncio.create_task(front.get_or_default("a", 99))
    await started.wait()
    try:
        await event(front, "a", 11 if change == "update" else None, expired=change == "expiry")
    finally:
        resume.set()
        assert await task == 10
    assert await front.get("a") == 11
    assert await front.get("a") == 11
    assert front.near_cache_stats.puts == 1


async def test_unrelated_read_and_newer_same_key_fill_win(front: Any) -> None:
    old, started, resume = delayed(10)
    front._request_factory.get_request = MagicMock(side_effect=[old, reply(12), reply(11)])
    task = asyncio.create_task(front.get("a"))
    await started.wait()
    try:
        assert await asyncio.wait_for(front.get("b"), 1) == 12
        await event(front, "a", 11)
        assert await asyncio.wait_for(front.get("a"), 1) == 11
    finally:
        resume.set()
        assert await task == 10
    assert await front.get("a") == 11
    assert front.near_cache_stats.puts == 2


@pytest.mark.parametrize("outcome", ["error", "cancel", "success"])
async def test_partial_bulk_waits_for_terminal_and_checks_each_key(front: Any, outcome: str) -> None:
    await front._near_cache.put(front._near_cache.identity("hot"), 1)
    started, resume = asyncio.Event(), asyncio.Event()

    async def rows() -> AsyncIterator[MapEntry[str, int]]:
        yield MapEntry("a", 10)
        yield MapEntry("b", 20)
        started.set()
        await resume.wait()
        if outcome == "error":
            raise ConnectionError("after rows")

    stream = reply(None)
    stream.aclose = AsyncMock()
    stream.__aiter__ = MagicMock(side_effect=lambda *_: rows())
    front._request_factory.get_all_request = MagicMock(return_value=stream)
    task = asyncio.create_task(front.get_all({"hot", "a", "b", "c"}))
    await started.wait()
    try:
        assert front.near_cache_stats.size == 1
        await event(front, "a", None)
        await event(front, "a", 11)
        await event(front, "c", 30)
    finally:
        if outcome == "cancel":
            task.cancel()
        resume.set()
        if outcome != "success":
            with pytest.raises(asyncio.CancelledError if outcome == "cancel" else ConnectionError):
                await task
        else:
            assert {e.key: e.value async for e in await task} == {"hot": 1, "a": 10, "b": 20}
    if outcome == "success":
        stream.aclose.assert_not_awaited()
    else:
        stream.aclose.assert_awaited_once()
    front._request_factory.get_all_request.assert_called_once_with({"a", "b", "c"})
    assert front.near_cache_stats.size == (2 if outcome == "success" else 1)
    assert not await front._near_cache.contains_key(front._near_cache.identity("a"))
    assert not await front._near_cache.contains_key(front._near_cache.identity("c"))


@pytest.mark.parametrize("cancel_owner", [False, True])
async def test_cancel_does_not_cancel_other_reader(front: Any, cancel_owner: bool) -> None:
    request, started, resume = delayed(10)
    front._request_factory.get_request = MagicMock(side_effect=[request, reply(11)])
    owner = asyncio.create_task(front.get("a"))
    await started.wait()
    waiter = asyncio.create_task(front.get("a"))
    await asyncio.sleep(0)
    assert not waiter.done()
    cancel, keep = (owner, waiter) if cancel_owner else (waiter, owner)
    cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel
    resume.set()
    assert await keep == await front.get("a") == (11 if cancel_owner else 10)
    assert not front._near_cache._fills and front._near_cache._active == 0


async def test_revoked_owner_counts_towards_limit_and_miss_time_once(front: Any) -> None:
    near = front._near_cache
    near._LIMIT = 1
    request, started, resume = delayed(10)
    front._request_factory.get_request = MagicMock(side_effect=[request, reply(11), reply(None), reply(12)])
    with patch("coherence._near.cur_time_millis", side_effect=[10, 18]):
        owner = asyncio.create_task(front.get("a"))
        await started.wait()
        await event(front, "a", 11)
        assert near._active == 1 and not near._fills
        assert await front.get("a") == 11
        assert not near.storage
        resume.set()
        assert await owner == 10
    assert near._active == 0 and near.stats.misses_duration == 8
    assert await front.get_or_default("a", 99) == 99
    assert await front.get("a") == 12


async def test_overlapping_writes_fence_before_and_after_timeout(front: Any) -> None:
    old, sent, deliver = delayed(10)
    one, first, complete = delayed(None)
    two, second, fail = delayed(None)
    two.result.side_effect = TimeoutError()
    factory = front._request_factory
    factory.get_request = MagicMock(side_effect=[old, reply(11), reply(12)])
    one._request = factory.put_request("a", 11)._request
    two._request = factory.put_request("a", 12)._request
    factory.put_request = MagicMock(side_effect=[one, two])
    factory.contains_key_request = MagicMock(return_value=reply(False))
    near = front._near_cache
    await near.put(near.identity("b"), 20)
    incoming = asyncio.create_task(front.get("a"))
    await sent.wait()
    put1 = asyncio.create_task(front.put("a", 11))
    await first.wait()
    put2 = asyncio.create_task(front.put("a", 12))
    await second.wait()
    complete.set()
    await put1
    assert await front.get("a") == 11
    assert not await near.contains_key(near.identity("a"))
    await near.put(near.identity("a"), 11)
    assert not await front.contains_key("a")
    assert await front.get("b") == 20
    fail.set()
    with pytest.raises(TimeoutError):
        await put2
    assert not near._writes
    assert await front.get("a") == 12
    deliver.set()
    assert await incoming == 10
    assert await front.get("a") == 12


@pytest.mark.parametrize("outcome", ["success", "error", "close", "timeout"])
@pytest.mark.parametrize("scoped", [True, False])
async def test_processor_fence_until_stream_terminal(front: Any, outcome: str, scoped: bool) -> None:
    near = front._near_cache
    await near.put(near.identity("a"), 1)
    await near.put(near.identity("b"), 2)
    front._stream_handler.send_proxy_request = AsyncMock()
    keys = {"a"} if scoped else None
    async with request_timeout(0.05 if outcome == "timeout" else 2):
        stream = await front.invoke_all(Processors.nop(), keys=keys)
    if keys is not None:
        keys.clear()
    assert near.blocked(near.identity("a"))
    assert near.blocked(near.identity("b")) is not scoped
    if outcome == "success":
        stream._done()
    elif outcome == "error":
        stream._err(ConnectionError("late failure"))
    elif outcome == "timeout":
        await asyncio.sleep(0.1)
    else:
        await stream.aclose()
    assert not near._writes and not near._global_writes
    assert not await near.contains_key(near.identity("a"))
    assert await near.contains_key(near.identity("b")) == scoped
