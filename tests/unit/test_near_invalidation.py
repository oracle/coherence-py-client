# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Admission, ownership and counter contracts for the opt-in near cache."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pymitter import EventEmitter

from coherence import CacheOptions, NearCacheOptions, Processors, Session
from coherence import _pof as pof
from coherence._near import Mutation, NearCache
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.client import NamedCacheClient, NamedCacheClientV1, OperationNotSupportedError
from coherence.entry import MapEntry
from coherence.local_cache import LocalCache
from coherence.serialization import JSONSerializer, PofSerializer

pytestmark = pytest.mark.asyncio


def options() -> CacheOptions:
    return CacheOptions(near_cache_options=NearCacheOptions(high_units=5, mode="invalidate"))


def session() -> Any:
    result = MagicMock(scope="", closed=False, _closed=False, format="json")
    result._ready_enabled = True
    result._ready_timeout_seconds = 2
    result._set_ready = AsyncMock()
    result._wait_for_ready = AsyncMock()
    result.options.request_timeout_seconds = 2
    result._emitter = EventEmitter()
    return result


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def cache(request: Any) -> AsyncIterator[Any]:
    handle = request.param("orders", session(), JSONSerializer(), options())
    manager = handle._events_manager
    manager._send = AsyncMock()
    await handle._post_create()
    (group,) = manager._filter_map.values()
    assert group.options[0]
    try:
        yield handle
    finally:
        await handle.release()
        assert not manager._gap_handlers and not handle.near_cache_stats.size


async def test_legacy_v0_ignores_update_and_unknown_protocol_fails_explicitly() -> None:
    handle: Any = NamedCacheClient(
        "legacy", session(), JSONSerializer(), CacheOptions(near_cache_options=NearCacheOptions(high_units=5))
    )
    await handle._post_create()
    assert handle.near_cache_stats is None and not handle._events_manager._filter_map
    await handle.release()
    unknown = session()
    unknown._protocol_version = 2
    with pytest.raises(OperationNotSupportedError, match="v0 or v1"):
        await Session.get_cache(unknown, "orders", options())


async def test_owned_values_typed_keys_and_stats(cache: Any) -> None:
    codec = cache._serializer
    stats = cache.near_cache_stats
    cache._get_remote = AsyncMock(side_effect=[{"a": [1]}, False, 0])
    loaded = await cache.get(True)
    loaded["a"].append(2)
    copy = await cache.get(True)
    assert copy == {"a": [1]}
    copy["a"].clear()
    assert await cache.get(1) is False
    assert await cache.get("1") == 0
    rows = {codec.serialize_key(e.key): e.value async for e in await cache.get_all({True, "1"})}
    assert rows == {codec.serialize_key(True): {"a": [1]}, codec.serialize_key("1"): 0}
    rows[codec.serialize_key(True)]["a"].clear()
    assert await cache.get(True) == {"a": [1]}
    assert await cache.contains_key(1)
    assert (stats.size, stats.hits, stats.misses, stats.puts) == (3, 5, 3, 3)
    expected = sum(
        len(codec.serialize_key(k)) + len(codec.serialize(v)) for k, v in [(True, {"a": [1]}), (1, False), ("1", 0)]
    )
    assert stats.bytes == expected
    stats.reset()
    assert stats.size == 3 and stats.bytes == expected and not stats.gets


async def test_distinguish_default_present_null_and_absence(cache: Any) -> None:
    async def remote(key: Any, default: Any) -> Any:
        return None if key == "null" else default

    cache._get_remote = AsyncMock(side_effect=remote)
    assert await cache.get_or_default("null", 42) is None
    assert await cache.get_or_default("other", 42) == 42
    assert await cache.get("other") is None
    assert cache.near_cache_stats.misses == 3 and cache.near_cache_stats.size == 0


async def test_bulk_late_rows_and_partial_cancellation(cache: Any) -> None:
    cache._get_remote = AsyncMock(return_value=["hot"])
    await cache.get("hot")
    sent, resume = asyncio.Event(), asyncio.Event()

    async def rows() -> AsyncIterator[Any]:
        yield MapEntry("a", ["old"])
        yield MapEntry("b", ["clean"])
        sent.set()
        await resume.wait()

    cache._get_all_remote = AsyncMock(side_effect=lambda _: rows())
    request = {"a", "b", "hot"}
    task = asyncio.create_task(cache.get_all(request))
    await sent.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cache.near_cache_stats.size == 1
    sent.clear()
    task = asyncio.create_task(cache.get_all(request))
    await sent.wait()
    request.clear()
    await notify(cache, "a")
    resume.set()
    values = {e.key: e.value async for e in await task}
    values["b"].clear()
    assert await cache.get("b") == ["clean"]
    assert cache.near_cache_stats.size == 2
    assert not cache._near_cache._fills and cache._near_cache._active == 0


async def notify(cache: Any, key: Any, *, broken: bool = False) -> None:
    manager = cache._events_manager
    (fid,) = manager._filter_id_listener_group_map
    await manager._deliver(
        MapEventMessage(
            id=2, key=b"" if broken else cache._serializer.serialize_key(key), newValue=b"not a value", filterIds=[fid]
        )
    )


async def test_invalidations_count_residents_and_bypass_is_separate(cache: Any) -> None:
    stats = cache.near_cache_stats
    cache._get_remote = AsyncMock(return_value="x")
    cache._contains_remote = AsyncMock(return_value=True)
    for key in ("a", "b", "c"):
        assert await cache.get(key) == "x"
    await notify(cache, "a")
    await notify(cache, "a")
    assert stats.invalidations == 1
    with Mutation(cache._near_cache, ["b"]) as write:
        write.unchanged = True
        assert await cache.get("b") == "x"
        assert await cache.contains_key("b")
        assert await cache.get("c") == "x"
    assert (stats.invalidations, stats.bypasses, stats.hits, stats.misses) == (2, 2, 1, 3)
    await notify(cache, "c", broken=True)
    assert stats.invalidations == 3 and stats.size == 0
    assert await cache.get("c") == "x"
    assert stats.bypasses == 3 and stats.size == 0
    stats.reset()
    assert stats.bypasses == stats.invalidations == 0


async def test_local_mutation_uses_original_identities_even_after_cancellation(cache: Any) -> None:
    cache._get_remote = AsyncMock(return_value="before")
    await cache.get("a")
    await cache.get("b")
    sent = asyncio.Event()

    async def hold(*args: Any) -> None:
        sent.set()
        await asyncio.Event().wait()

    if isinstance(cache, NamedCacheClientV1):
        cache._stream_handler.send_proxy_request = hold
    else:
        cache._client_stub.putAll = hold
    changes = {"a": "after"}
    task = asyncio.create_task(cache.put_all(changes))
    await sent.wait()
    changes.clear()
    changes["b"] = "unrelated"
    assert await cache.get("a") == "before"
    assert await cache.get("b") == "before"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not cache._near_cache._writes
    assert await cache.get("a") == "before"
    stats = cache.near_cache_stats
    assert (stats.misses, stats.hits, stats.invalidations, stats.bypasses) == (3, 1, 1, 1)


async def test_pof_integer_long_and_boolean_identity() -> None:
    near: NearCache[Any, Any] = NearCache("typed", NearCacheOptions(mode="invalidate", high_units=4), PofSerializer())
    keys = [pof.Int32(1), pof.Int64(1), True]
    for key, value in zip(keys, ["int", "long", "bool"]):
        assert await near.read(key, lambda: True, AsyncMock(return_value=value)) == value
    assert near.stats.size == 3
    with Mutation(near, [keys[1]]):
        assert near.stats.size == 2
    assert await near.read(True, lambda: True, AsyncMock()) == "bool"
    assert await near.read(keys[0], lambda: True, AsyncMock()) == "int"


async def test_bytes_include_incoming_and_replacement_before_pruning() -> None:
    near: LocalCache[bytes, bytes] = LocalCache("bytes", NearCacheOptions(mode="invalidate", high_units_memory=8))
    await near.put(b"a", b"123")
    await near.put(b"b", b"456")
    assert near.stats.bytes == 8
    await near.put(b"b", b"xyz")
    assert near.stats.size == 2 and near.stats.prunes == 0 and near.stats.bytes == 8
    await near.put(b"c", b"12345678")
    assert near.stats.size == 2 and near.stats.prunes == 0
    await near.put(b"b", b"12345678")
    assert near.stats.size == 1 and near.stats.bytes == 4 and await near.get(b"a") == b"123"
    await near.put(b"c", b"1234")
    assert near.stats.num_pruned == 1 and near.stats.bytes == 5
    assert await near.get(b"a") is None


async def test_replacement_does_not_prune_or_expire_new_row() -> None:
    near: LocalCache[str, str] = LocalCache("ttl", NearCacheOptions(high_units=2))
    with patch("coherence.local_cache.cur_time_millis", return_value=1000):
        await near.put("a", "old", 500)
        await near.put("b", "other", 3000)
        await near.put("a", "new", 1500)
    assert near.stats.prunes == 0 and len(near._expiries) == 2
    with patch("coherence.local_cache.cur_time_millis", return_value=1700):
        assert await near.get("a") == "new"
    with patch("coherence.local_cache.cur_time_millis", return_value=2800):
        assert await near.get("a") is None and await near.get("b") == "other"
    assert near.stats.num_expired == 1


async def test_release_during_readiness_cannot_dispatch_write(cache: Any) -> None:
    entered, resume = asyncio.Event(), asyncio.Event()

    async def wait() -> None:
        entered.set()
        await resume.wait()

    cache._session._wait_for_ready = wait
    cache._request_factory.put_request = MagicMock()
    task = asyncio.create_task(cache.put("a", "stale"))
    await entered.wait()
    await cache.release()
    resume.set()
    with pytest.raises((RuntimeError, ConnectionError)):
        await task
    cache._request_factory.put_request.assert_not_called()


async def test_v0_processor_abandonment_finishes_on_transport_cancel() -> None:
    handle: Any = NamedCacheClient("orders", session(), JSONSerializer(), options())
    handle._events_manager._send = AsyncMock()
    await handle._post_create()
    rpc = asyncio.get_running_loop().create_future()
    handle._client_stub.invokeAll = MagicMock(return_value=rpc)
    handle._get_remote = AsyncMock(return_value="x")
    try:
        assert await handle.get("a") == "x"
        stream = await handle.invoke_all(Processors.extract(), keys={"a"})
        assert handle.near_cache_stats.invalidations == 1
        assert await handle.get("a") == "x" and handle.near_cache_stats.bypasses == 1
        await stream.aclose()
        await asyncio.sleep(0)
        assert rpc.cancelled()
        assert not handle._near_cache._writes
        assert await handle.get("a") == "x" and handle.near_cache_stats.size == 1
    finally:
        await handle.release()


async def test_default_v0_listener_cannot_reopen_after_bad_provisional_key() -> None:
    handle: Any = NamedCacheClient("orders", session(), JSONSerializer(), options())

    async def provisional(*args: Any) -> None:
        await notify(handle, "bad", broken=True)

    handle._events_manager._send = AsyncMock(side_effect=provisional)
    await handle._post_create()
    try:
        assert handle._near_token() is None
        handle._get_remote = AsyncMock(return_value="live")
        assert await handle.get("a") == "live"
        assert handle.near_cache_stats.bypasses == 1 and handle.near_cache_stats.size == 0
    finally:
        await handle.release()


@pytest.mark.parametrize("bad_key", ["a", "unexpected"])
async def test_invalid_bulk_response_cannot_partially_warm(cache: Any, bad_key: str) -> None:
    async def results() -> AsyncIterator[Any]:
        yield MapEntry("a", "first")
        yield MapEntry(bad_key, "second")

    cache._get_all_remote = AsyncMock(side_effect=lambda _: results())
    with pytest.raises(ValueError, match="Unexpected or duplicate"):
        await cache.get_all({"a", "b"})
    assert cache.near_cache_stats.size == cache.near_cache_stats.puts == 0
    assert not cache._near_cache._fills and not cache._near_cache._active
