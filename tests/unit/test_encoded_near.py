# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise frame admission through the public encoded facade on both transports."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from coherence import CacheOptions, NearCacheOptions, PofFrame, Session
from coherence import _pof as pof
from coherence._near import Mutation
from coherence.client import NamedCacheClient, NamedCacheClientV1, OperationNotSupportedError
from coherence.entry import MapEntry
from coherence.serialization import PofSerializer
from tests.unit.test_near_invalidation import notify, session

pytestmark = pytest.mark.asyncio
UNKNOWN = PofFrame(bytes.fromhex("15939c010040"))
NULL = PofFrame(bytes.fromhex("1564"))


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def parent(request: Any) -> AsyncIterator[Any]:
    options = NearCacheOptions(mode="invalidate", encoded=True, high_units_memory=32, ttl=60000)
    owner = session()
    owner.format = "pof"
    cache = request.param("orders", owner, PofSerializer(), CacheOptions(near_cache_options=options))
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    try:
        yield cache
    finally:
        await cache.release()
        assert not cache._near_cache._fills and not cache._near_cache._active
        assert cache.near_cache_stats.bytes == cache.near_cache_stats.size == 0


async def test_explicit_options() -> None:
    opts = NearCacheOptions(mode="invalidate", encoded=True, high_units=1)
    assert opts != NearCacheOptions(mode="invalidate", high_units=1)
    assert "encoded=True" in str(opts)
    with pytest.raises(ValueError, match="invalidate"):
        NearCacheOptions(encoded=True, high_units=1)
    with pytest.raises(OperationNotSupportedError, match="POF"):
        await Session.get_cache(session(), "orders", CacheOptions(near_cache_options=opts))


async def test_raw_null_and_unregistered_values_are_owned(parent: Any) -> None:
    raw = parent.encoded()
    stats = parent.near_cache_stats
    buf = bytearray(UNKNOWN.data)
    raw._get_remote = AsyncMock(side_effect=[PofFrame(buf), NULL, None, None])
    assert await raw.get("a") == UNKNOWN
    assert await raw.get("b") == NULL
    buf[:] = bytes(len(buf))
    assert await parent.encoded().get("a") == UNKNOWN
    assert await raw.get("b") == NULL
    assert await raw.get("c") is None
    assert await raw.get("c") is None
    assert (stats.size, stats.bytes, stats.hits, stats.misses) == (2, 16, 2, 4)
    parent._get_remote = AsyncMock(return_value="typed")
    parent._contains_remote = AsyncMock(return_value=False)
    assert await parent.get("a") == "typed"
    assert not await parent.contains_key("b")
    assert stats.hits == 2 and stats.misses == 4
    await notify(parent, "a")
    assert stats.bytes == 6 and stats.invalidations == 1


async def test_invalidation_fences_owner_and_joiner(parent: Any) -> None:
    raw = parent.encoded()
    started = asyncio.Event()
    release = asyncio.Event()

    async def old(key: str) -> PofFrame:
        started.set()
        await release.wait()
        return UNKNOWN

    raw._get_remote = old
    late = asyncio.create_task(raw.get("a"))
    await started.wait()
    raw._get_remote = AsyncMock(return_value=NULL)
    joined = asyncio.create_task(raw.get("a"))
    await asyncio.sleep(0)
    raw._get_remote.assert_not_called()
    await notify(parent, "a")
    assert await joined == NULL
    release.set()
    assert await late == UNKNOWN
    assert await raw.get("a") == NULL
    raw._get_remote.assert_awaited_once()
    with Mutation(parent._near_cache, ["a"]):
        assert await raw.get("a") == NULL
    assert parent.near_cache_stats.bypasses == 1 and not parent.near_cache_stats.size


async def test_gap_and_retired_generation(parent: Any) -> None:
    raw = parent.encoded()
    ready = parent._events_manager._ready
    ready.clear()

    async def restore() -> None:
        ready.set()

    parent._session._wait_for_ready = restore
    raw._get_remote = AsyncMock(return_value=NULL)
    assert await raw.get("a") == NULL
    stats = parent.near_cache_stats
    assert stats.bypasses == 1 and stats.size == stats.misses == 0

    async def retire(key: str) -> PofFrame:
        parent._invalidate_near_cache()
        return UNKNOWN

    raw._get_remote = retire
    assert await raw.get("a") == UNKNOWN
    assert stats.size == 0


async def test_bulk_only_admits_clean_results(parent: Any) -> None:
    raw = parent.encoded()
    a, b = pof.Int32(1), pof.Int64(1)
    stats = parent.near_cache_stats

    async def rows() -> AsyncIterator[MapEntry[Any, PofFrame]]:
        yield MapEntry(a, UNKNOWN)
        await notify(parent, a)
        yield MapEntry(b, NULL)

    raw._get_all_remote = AsyncMock(return_value=rows())
    assert {e.key: e.value async for e in await raw.get_all({a, b})} == {a: UNKNOWN, b: NULL}
    assert stats.size == 1 and await raw.get(b) == NULL

    async def failed() -> AsyncIterator[MapEntry[Any, PofFrame]]:
        yield MapEntry(a, NULL)
        raise RuntimeError("terminal error")

    raw._get_all_remote = AsyncMock(return_value=failed())
    with pytest.raises(RuntimeError, match="terminal error"):
        await raw.get_all({a, b})
    raw._get_all_remote.assert_awaited_once_with({a})
    assert stats.size == 1 and stats.hits == 2


async def test_limits_and_cancellation(parent: Any) -> None:
    raw = parent.encoded()
    too_large = PofFrame(pof.encode(bytes(32)))
    raw._get_remote = AsyncMock(return_value=too_large)
    assert await raw.get("a") == too_large
    assert not parent.near_cache_stats.size
    started = asyncio.Event()

    async def pending(key: str) -> None:
        started.set()
        await asyncio.Future()

    raw._get_remote = pending
    task = asyncio.create_task(raw.get("a"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert parent._near_cache._active == 0
    raw._get_remote = AsyncMock(return_value=NULL)
    assert await raw.get("a") == NULL


async def test_expiry_and_slot_limit(parent: Any) -> None:
    raw = parent.encoded()
    raw._get_remote = AsyncMock(side_effect=[NULL, UNKNOWN, NULL])
    stats = parent.near_cache_stats
    with patch("coherence.local_cache.cur_time_millis", return_value=1000):
        assert await raw.get("a") == NULL
        assert stats.bytes == 6
    with patch("coherence.local_cache.cur_time_millis", return_value=63000):
        assert await raw.get("a") == UNKNOWN
        assert stats.num_expired == 1 and stats.bytes == 10
        with patch.object(parent._near_cache, "_LIMIT", 0):
            assert await raw.get("b") == NULL
            assert await raw.get("a") == UNKNOWN
        assert (stats.hits, stats.misses, stats.bypasses, stats.size) == (1, 2, 1, 1)
