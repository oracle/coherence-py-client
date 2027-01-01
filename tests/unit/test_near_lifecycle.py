# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Control the order of cache notifications, subscription ACKs and read replies."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pymitter import EventEmitter

from coherence import CacheOptions, NearCacheOptions, Session
from coherence._messaging import Messaging
from coherence.client import NamedCacheClientV1
from coherence.entry import MapEntry
from coherence.event import MapLifecycleEvent, SessionLifecycleEvent
from coherence.serialization import JSONSerializer

pytestmark = pytest.mark.asyncio


def options(expiry: int = 0) -> CacheOptions:
    return CacheOptions(expiry, NearCacheOptions(ttl=5000, high_units=10))


@pytest_asyncio.fixture
async def front() -> AsyncIterator[Any]:
    session = MagicMock(scope="", closed=False)
    session._watch_task = asyncio.get_running_loop().create_future()
    session._state_change = None
    session._close_lock = asyncio.Lock()
    session._messaging = Messaging(session)
    session._channel.close = AsyncMock()
    session._ready_enabled = True
    session._ready_timeout_seconds = 2
    session._set_ready = AsyncMock()
    session._wait_for_ready = AsyncMock()
    session.options.request_timeout_seconds = 2
    session._emitter = EventEmitter()
    cache: Any = NamedCacheClientV1("orders", session, JSONSerializer(), options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    cache._request_factory.ensure_request = MagicMock(return_value=reply(42))
    try:
        yield cache
    finally:
        await cache.release()
        assert not cache._events_manager._gap_handlers
        assert not cache._events_manager._recovery
        assert not cache._stream_handler._observers


def reply(value: Any) -> Any:
    result = MagicMock()
    result.dispatch = AsyncMock()
    result.result.return_value = value
    return result


@pytest.mark.parametrize("other", [CacheOptions(), options(500), CacheOptions(0, NearCacheOptions(ttl=1000))])
async def test_handle_options_in_both_orders(front: Any, other: CacheOptions) -> None:
    session = front.session
    session._lock = asyncio.Lock()
    session._caches = {"orders": front}
    session._closed = False
    for first, second in ((options(), other), (other, options())):
        front._cache_options = first
        assert await Session.get_cache(session, "orders", first) is front
        with pytest.raises(ValueError, match="different CacheOptions"):
            await Session.get_cache(session, "orders", second)


async def test_remote_truncate_purges_before_public_callbacks(front: Any) -> None:
    near = front._near_cache
    await near.put(near.identity("a"), "old")
    stats = front.near_cache_stats
    assert stats.bytes > 0
    seen = []
    event = MapLifecycleEvent.TRUNCATED
    front.on(event, lambda name: seen.append((name, stats.size, stats.bytes)))
    front._internal_emitter.emit(event.value, "another")
    assert stats.size == 1
    front._internal_emitter.emit(event.value, front.name)
    assert seen == [("orders", 0, 0)]
    assert front.near_cache_stats is stats
    assert stats.puts == 1
    assert not near._expiries
    front._request_factory.get_request = MagicMock(return_value=reply("current"))
    assert await front.get("a") == "current"
    assert await front.get("a") == "current"
    assert (stats.misses, stats.hits, stats.puts) == (1, 1, 2)


async def test_gap_purges_and_read_started_before_ack_bypasses_front(front: Any) -> None:
    manager = front._events_manager
    await front._near_cache.put(front._near_cache.identity("a"), "old")
    stats = front.near_cache_stats
    manager._disconnect()
    assert (stats.size, stats.bytes) == (0, 0)
    sent, ack = asyncio.Event(), asyncio.Event()

    async def hold(*args: Any) -> None:
        sent.set()
        await ack.wait()

    manager._send = AsyncMock(side_effect=hold)
    front._request_factory.get_request = MagicMock(side_effect=[reply("during"), reply("current")])
    async with asyncio.timeout(2):
        restore = asyncio.create_task(manager._reconnect())
        await sent.wait()
        read = asyncio.create_task(front.get_or_default("a", "default"))
        await asyncio.sleep(0)
        assert not read.done()
        assert not front._request_factory.get_request.called
        ack.set()
        await restore
        assert await read == "during"
        assert (stats.gets, stats.size, stats.puts) == (0, 0, 1)
        assert await front.get("a") == "current"
        assert await front.get("a") == "current"
        assert (stats.hits, stats.misses, stats.puts) == (1, 1, 2)


@pytest.mark.parametrize("event", ["truncate", "disconnect", "destroy", "release"])
async def test_late_reply_cannot_revive_cleared_state(front: Any, event: str) -> None:
    sent, resume = asyncio.Event(), asyncio.Event()

    async def hold(handler: Any) -> None:
        sent.set()
        await resume.wait()

    old = reply("old")
    old.dispatch.side_effect = hold
    front._request_factory.get_request = MagicMock(side_effect=[old, reply("new")])
    async with asyncio.timeout(2):
        reader = asyncio.create_task(front.get("a"))
        await sent.wait()
        if event == "truncate":
            front._internal_emitter.emit(MapLifecycleEvent.TRUNCATED.value, front.name)
        elif event == "disconnect":
            front._events_manager._disconnect()
            # Restoring the cache must not wait for this outstanding miss.
            await front._events_manager._reconnect()
        elif event == "destroy":
            front._internal_emitter.emit(MapLifecycleEvent.DESTROYED.value, front.name)
        else:
            await front.release()
        resume.set()
        await reader
        assert front.near_cache_stats.size == front.near_cache_stats.puts == 0
        if front.active:
            assert await front.get("a") == "new"
        else:
            with pytest.raises(RuntimeError, match="released|destroyed"):
                await front.get("a")


async def test_truncate_during_partially_cached_bulk_read(front: Any) -> None:
    await front._near_cache.put(front._near_cache.identity("a"), "resident")
    sent, resume = asyncio.Event(), asyncio.Event()

    async def rows() -> AsyncIterator[MapEntry[str, str]]:
        yield MapEntry("b", "first")
        sent.set()
        await resume.wait()
        yield MapEntry("c", "late")

    stream = reply(None)
    stream.__aiter__ = MagicMock(side_effect=lambda *_: rows())
    front._request_factory.get_all_request = MagicMock(return_value=stream)
    async with asyncio.timeout(2):
        reader = asyncio.create_task(front.get_all({"a", "b", "c"}))
        await sent.wait()
        front._internal_emitter.emit(MapLifecycleEvent.TRUNCATED.value, front.name)
        resume.set()
        assert {e.key async for e in await reader} == {"a", "b", "c"}
        assert front.near_cache_stats.size == front.near_cache_stats.bytes == 0
        front._request_factory.contains_key_request = MagicMock(return_value=reply(False))
        assert not await front.contains_key("c")


async def test_gap_during_session_wait_does_not_hit_new_generation(front: Any) -> None:
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        waiting.set()
        await resume.wait()

    front.session._wait_for_ready = hold
    front._request_factory.get_request = MagicMock(return_value=reply("backing"))
    async with asyncio.timeout(2):
        task = asyncio.create_task(front.get("a"))
        await waiting.wait()
        front._events_manager._disconnect()
        await front._events_manager._reconnect()
        await front._near_cache.put(front._near_cache.identity("a"), "newer")
        resume.set()
        assert await task == "backing"
        assert front.near_cache_stats.gets == 0
        assert await front.get("a") == "newer"
        assert front.near_cache_stats.hits == 1


async def test_session_close_invalidates_before_session_callbacks(front: Any) -> None:
    session = front.session
    session._closed = False
    session._caches = {front.name: front}
    await front._near_cache.put(front._near_cache.identity("a"), "old")
    stats = front.near_cache_stats
    seen = []
    session._emitter.on(SessionLifecycleEvent.CLOSED.value, lambda: seen.append((stats.size, stats.bytes)))
    await Session.close(session)
    assert seen == [(0, 0)]
    assert stats.puts == 1
    assert front.released
    with pytest.raises(RuntimeError, match="released"):
        await front.get("a")


async def test_late_release_does_not_forget_recreated_handle(front: Any) -> None:
    session = front.session
    session._caches = {front.name: front}
    Session._setup_event_handlers(session, front)
    await front._near_cache.put(front._near_cache.identity("a"), "old")
    front._internal_emitter.emit(MapLifecycleEvent.DESTROYED.value, front.name)
    assert front.near_cache_stats.size == 0
    assert not session._caches
    replacement = MagicMock()
    session._caches[front.name] = replacement
    # Local destroy can receive the server's Destroyed event before its own completion.
    front._internal_emitter.emit(MapLifecycleEvent.RELEASED.value, front.name)
    assert session._caches[front.name] is replacement


async def test_session_closed_during_initial_ack_never_publishes_handle(front: Any) -> None:
    session = front.session
    session._closed = False
    session._protocol_version = 1
    session._serializer = JSONSerializer()
    session._lock = asyncio.Lock()
    session._caches = {}
    registered, ack = asyncio.Event(), asyncio.Event()

    async def hold(*args: Any) -> None:
        registered.set()
        await ack.wait()

    with (
        patch.object(NamedCacheClientV1, "_ensure_cache", new_callable=AsyncMock),
        patch("coherence.event._MapEventsManagerV1._send", side_effect=hold),
    ):
        async with asyncio.timeout(2):
            opening = asyncio.create_task(Session.get_cache(session, "new", options()))
            await registered.wait()
            await Session.close(session)
            ack.set()
            with pytest.raises(RuntimeError, match="closed"):
                await opening
            assert not session._caches


async def test_failed_resubscription_remains_cold_through_retry(front: Any) -> None:
    manager = front._events_manager
    await front._near_cache.put(front._near_cache.identity("a"), "old")
    stats = front.near_cache_stats
    manager._disconnect()
    retry, accept = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def send(*args: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("subscription rejected")
        retry.set()
        await accept.wait()

    manager._send = AsyncMock(side_effect=send)
    front._request_factory.get_request = MagicMock(return_value=reply("fresh"))
    async with asyncio.timeout(2):
        reconnect = asyncio.create_task(manager._reconnect())
        reader = asyncio.create_task(front.get("a"))
        await retry.wait()
        assert not reader.done()
        assert stats.size == stats.bytes == stats.gets == 0
        accept.set()
        await reconnect
        assert await reader == "fresh"
        assert stats.size == stats.gets == 0
        assert await front.get("a") == "fresh"
        assert stats.size == stats.misses == 1
        assert attempts == 2
