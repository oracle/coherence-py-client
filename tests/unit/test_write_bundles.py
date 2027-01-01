# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Control dispatch and terminal delivery separately for each cache transport."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from coherence import CacheOptions, NearCacheOptions, Session, WriteOutcomeUnknown
from coherence import cache_service_messages_v1_pb2 as pb
from coherence._messaging import pack, unpack
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import Complete
from coherence.proxy_service_messages_v1_pb2 import InitResponse
from coherence.serialization import JSONSerializer
from tests.unit.test_bulk_targets import Lossy
from tests.unit.test_near_invalidation import session
from tests.unit.test_read_bundles import Call, Wire, caller, encode

pytestmark = pytest.mark.asyncio
OK = encode([True, None])


class Batch(Call):
    def __init__(
        self,
        keys: list[bytes],
        values: list[bytes] | None = None,
        ttl: int = 0,
        *,
        observer: Any = None,
        metadata: Any = None,
    ):
        super().__init__(keys, observer, metadata)
        self.values = values
        self.ttl = ttl


class Writes:
    def __init__(self, cache: Any):
        self.cache = cache
        self.calls: asyncio.Queue[Batch] = asyncio.Queue()
        if isinstance(cache, NamedCacheClientV1):
            cache._request_factory.cache_id = 23
            cache._stream_handler.send_proxy_request = self.v1
        else:
            cache._client_stub.putAll = self.put
            cache._client_stub.invokeAll = self.remove

    async def put(self, request: Any, metadata: Any) -> None:
        assert request.cache == "bundle" and request.scope == "test" and request.format == "json"
        call = Batch([e.key for e in request.entry], [e.value for e in request.entry], request.ttl, metadata=metadata)
        self.calls.put_nowait(call)
        try:
            async for _ in call:
                pytest.fail("Unexpected put response")
        finally:
            call.cancel()

    def remove(self, request: Any, metadata: Any) -> Batch:
        assert request.scope == "test" and request.processor and not request.filter
        call = Batch(list(request.keys), metadata=metadata)
        self.calls.put_nowait(call)
        return call

    async def v1(self, request: Any) -> None:
        msg = unpack(request.message, pb.NamedCacheRequest())
        assert msg.cacheId == 23
        observer = self.cache._stream_handler._observers[request.id]
        if msg.type == pb.Invoke:
            execute = unpack(msg.message, pb.ExecuteRequest())
            assert execute.agent and execute.keys.HasField("keys")
            batch = Batch(list(execute.keys.keys.values), observer=observer)
        else:
            assert msg.type == pb.PutAll
            put = unpack(msg.message, pb.PutAllRequest())
            batch = Batch([e.key for e in put.entries], [e.value for e in put.entries], put.ttl, observer=observer)
        self.calls.put_nowait(batch)

    async def next(self) -> Batch:
        return await asyncio.wait_for(self.calls.get(), 2)


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def script(request: Any) -> AsyncIterator[Writes]:
    owner = session()
    owner.scope = "test"
    options = CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units=10))
    cache = request.param("bundle", owner, JSONSerializer(), options)
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    try:
        yield Writes(cache)
    finally:
        if cache.active:
            await cache.release()
        assert not cache._bundlers
        if isinstance(cache, NamedCacheClientV1):
            assert not cache._stream_handler._observers


async def test_order_identity_and_frozen_values(script: Writes) -> None:
    async with script.cache.write_bundler(max_size=4, delay_millis=100) as b:
        value = ["old"]
        token = caller.set("private")
        try:
            tasks = [
                asyncio.create_task(coro) for coro in (b.put(True, value), b.put(1, 0), b.put(True, False), b.remove(1))
            ]
            await asyncio.sleep(0)
            value.append("new")
            first = await script.next()
            assert first.context == "none"
            assert first.keys == [encode(True), encode(1)] and first.values == [encode(["old"]), encode(0)]
            assert script.calls.empty()
            first.finish()
            second = await script.next()
            assert second.keys == [encode(True)] and second.values == [encode(False)]
            second.finish()
            last = await script.next()
            assert last.keys == [encode(1)] and last.values is None
            last.row(encode(1), OK)
            await asyncio.sleep(0)
            assert not tasks[-1].done()
            last.finish()
            assert await asyncio.gather(*tasks) == [None] * 4
        finally:
            caller.reset(token)


async def test_limits_expiry_and_validation(script: Writes) -> None:
    cache = script.cache
    for size, delay in ((0, 1), (1025, 1), (True, 1), (1, False), (1, 0)):
        with pytest.raises(ValueError):
            cache.write_bundler(max_size=size, delay_millis=delay)
    cache._default_expiry = 60
    async with cache.write_bundler(max_size=3, delay_millis=10) as b:
        for ttl in (-2, 1.1, 2**31, False):
            with pytest.raises(ValueError):
                await b.put("key", 42, ttl)
        with pytest.raises(ValueError):
            await b.put(Lossy(1, "east"), "x", 0)
        with pytest.raises(ValueError):
            await b.remove(None)
        with pytest.raises(ValueError):
            await b.remove("x", deadline=float("nan"))
        with pytest.raises(TimeoutError):
            await b.remove("x", deadline=0)
        if isinstance(cache, NamedCacheClientV1):
            for nonzero in (None, -1, 10):
                with pytest.raises(ValueError, match="nonzero TTL"):
                    await b.put("x", "x", nonzero)
            assert script.calls.empty()
        else:
            pending = asyncio.gather(b.put("a", 1), b.put("b", 2, -1), b.put("c", 3, 0))
            for expiry in (60, -1, 0):
                batch = await script.next()
                assert batch.ttl == expiry
                batch.finish()
            await pending
        task = asyncio.create_task(b.put("a", None, 0))
        batch = await script.next()
        assert batch.ttl == 0 and batch.values == [encode(None)]
        batch.finish()
        await task


@pytest.mark.parametrize("failure", ["error", "missing", "duplicate", "unexpected", "wrong", "empty"])
async def test_all_rows_and_terminal_required(script: Writes, failure: str) -> None:
    cache = script.cache
    async with cache.write_bundler(max_size=2, delay_millis=5000) as b:
        tasks = [asyncio.create_task(b.remove(k)) for k in ("a", "b")]
        call = await script.next()
        queued = asyncio.create_task(b.put("later", 1))
        call.row(encode("a"), OK)
        await asyncio.sleep(0)
        assert not any(t.done() for t in tasks)
        if failure != "missing":
            key = {"duplicate": "a", "unexpected": "other"}.get(failure, "b")
            value = {"wrong": encode([1, None]), "empty": b""}.get(failure, OK)
            call.row(encode(key), value)
        call.finish(ValueError("server failed after first mutation") if failure == "error" else None)
        for task in tasks:
            with pytest.raises(WriteOutcomeUnknown) as err:
                await task
            assert err.value.__cause__ is not None
        with pytest.raises(RuntimeError, match="closed"):
            await queued
        assert b.closed and script.calls.empty()
    async with cache.write_bundler(max_size=1, delay_millis=1) as fresh:
        retry = asyncio.create_task(fresh.put("independent", "ok"))
        call = await script.next()
        assert call.keys == [encode("independent")]
        call.finish()
        await retry


async def test_collect_and_ready_cancellation(script: Writes) -> None:
    cache = script.cache
    started = asyncio.Event()
    release = asyncio.Event()

    async def wait() -> None:
        started.set()
        await release.wait()

    cache._session._wait_for_ready = wait
    async with cache.write_bundler(max_size=2, delay_millis=5000) as b:
        early = asyncio.create_task(b.remove("drop"))
        await asyncio.sleep(0)
        early.cancel()
        with pytest.raises(asyncio.CancelledError):
            await early
        a = asyncio.create_task(b.remove("a"))
        c = asyncio.create_task(b.remove("c"))
        await asyncio.wait_for(started.wait(), 1)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        release.set()
        batch = await script.next()
        assert batch.keys == [encode("c")]
        batch.row(encode("c"), OK)
        batch.finish()
        await c
        assert script.calls.empty()
        # Cancel the entire sealed batch before readiness. Never send
        # an empty v0 repeated key list, which would select every entry.
        started.clear()
        release.clear()
        both = asyncio.gather(b.remove("d"), b.remove("e"))
        await asyncio.wait_for(started.wait(), 1)
        both.cancel()
        with pytest.raises(asyncio.CancelledError):
            await both
        release.set()
        await asyncio.sleep(0)
        assert script.calls.empty()


async def test_inflight_cancel_and_deadline_fences(script: Writes) -> None:
    cache = script.cache
    cache._get_remote = AsyncMock(return_value="seed")
    async with await cache.near() as reader, cache.write_bundler(max_size=2, delay_millis=5000) as b:
        assert await reader.get("a") == await cache.get("a") == "seed"
        first = asyncio.create_task(b.put("a", 1))
        second = asyncio.create_task(b.put("b", 2))
        call = await script.next()
        assert not cache.near_cache_stats.size and not reader.stats.size
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(TimeoutError):
            await b.put("a", 3, deadline=asyncio.get_running_loop().time() + 0.02)
        assert await reader.get("a") == await cache.get("a") == "seed"
        assert not cache.near_cache_stats.size and not reader.stats.size
        assert script.calls.empty()
        call.finish()
        await second
        assert await reader.get("a") == await cache.get("a") == "seed"
        assert cache.near_cache_stats.size == reader.stats.size == 1


@pytest.mark.parametrize("stop", ["bundler", "release", "session", "error"])
async def test_retirement(script: Writes, stop: str) -> None:
    cache = script.cache
    b = cache.write_bundler(max_size=1, delay_millis=5000)
    first = asyncio.create_task(b.put("a", 1))
    call = await script.next()
    queued = asyncio.create_task(b.put("b", 2))
    await asyncio.sleep(0)
    if stop == "release":
        await cache.release()
    elif stop == "session":
        owner = cache.session
        owner._close_lock = asyncio.Lock()
        owner._caches = {cache.name: cache}
        owner._channel = None
        owner._watch_task = asyncio.current_task()
        owner._state_change = None
        await Session.close(owner)
    elif stop == "error":
        call.finish(RuntimeError("lost terminal"))
    else:
        await asyncio.gather(b.close(), b.close())
    with pytest.raises(WriteOutcomeUnknown):
        await first
    with pytest.raises(RuntimeError, match="closed"):
        await queued
    await b.close()
    assert b.closed and script.calls.empty()
    assert not cache._near_cache._writes


async def test_private_metadata_and_id(script: Writes) -> None:
    cache = script.cache
    headers = (("x-write-id", "one"),)
    async with cache.write_bundler(max_size=4, delay_millis=5000) as b:
        if isinstance(cache, NamedCacheClientV1):
            with patch("coherence.bundle.ProxyServiceStub") as stub:
                async with asyncio.timeout(2):
                    for _ in range(2):
                        wire = Wire()
                        stub.return_value.subChannel.return_value = wire
                        task = asyncio.create_task(b.put("solo", 7, metadata=headers))
                        init = await wire.sent.get()
                        wire.respond(init.id, init=InitResponse(protocolVersion=1))
                        ensure = await wire.sent.get()
                        assert unpack(ensure.message, pb.NamedCacheRequest()).type == pb.EnsureCache
                        wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=71)))
                        wire.respond(ensure.id, complete=Complete())
                        request = await wire.sent.get()
                        msg = unpack(request.message, pb.NamedCacheRequest())
                        assert msg.cacheId == 71 and msg.type == pb.PutAll
                        wire.respond(request.id, complete=Complete())
                        await task
                        assert wire.cancelled
                        stub.return_value.subChannel.assert_called_with(
                            metadata=headers, wait_for_ready=cache.session._ready_enabled
                        )
                assert stub.return_value.subChannel.call_count == 2
        else:
            both = asyncio.gather(b.put("solo", 1, metadata=headers), b.put("solo", 2, metadata=headers))
            for i in (1, 2):
                call = await script.next()
                assert call.metadata == headers and call.values == [encode(i)]
                call.finish()
            await both
        assert script.calls.empty()


async def test_expired_caller_cannot_release_fence_early(script: Writes) -> None:
    cache = script.cache
    async with cache.write_bundler(max_size=2, delay_millis=5000) as b:
        limit = asyncio.get_running_loop().time() + 0.2
        impatient = asyncio.create_task(b.put("x", 1, deadline=limit))
        sibling = asyncio.create_task(b.put("y", 2))
        sent = await script.next()
        assert sent.keys == [encode("x"), encode("y")]
        with pytest.raises(TimeoutError):
            await impatient
        assert cache._near_cache.blocked(encode("x"))
        following = asyncio.create_task(b.remove("x"))
        await asyncio.sleep(0)
        assert script.calls.empty()
        sent.finish()
        await sibling
        after = asyncio.create_task(b.remove("y"))
        second = await script.next()
        assert second.keys == [encode("x"), encode("y")]
        for key in second.keys:
            second.row(key, OK)
        second.finish()
        await asyncio.gather(following, after)
        assert not cache._near_cache._writes


async def test_private_cancellation_after_ensure_never_dispatched() -> None:
    cache: Any = NamedCacheClientV1("bundle", session(), JSONSerializer())
    try:
        async with asyncio.timeout(2), cache.write_bundler(max_size=1, delay_millis=1) as b:
            with patch("coherence.bundle.ProxyServiceStub") as stub:
                wire = Wire()
                stub.return_value.subChannel.return_value = wire
                pending = asyncio.create_task(b.remove("x", metadata=()))
                init = await wire.sent.get()
                wire.respond(init.id, init=InitResponse(protocolVersion=1))
                ensure = await wire.sent.get()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=71)))
                wire.respond(ensure.id, complete=Complete())
                while not wire.cancelled:
                    await asyncio.sleep(0)
                assert wire.sent.empty() and not b.closed
    finally:
        await cache.release()


async def test_failed_readiness_leaves_worker_available(script: Writes) -> None:
    cache = script.cache
    cache._session._wait_for_ready = AsyncMock(side_effect=[ConnectionError("unavailable"), None])
    async with cache.write_bundler(max_size=1, delay_millis=1) as b:
        with pytest.raises(ConnectionError, match="unavailable"):
            await b.put("a", "not sent")
        assert script.calls.empty() and not b.closed
        task = asyncio.create_task(b.remove("b"))
        call = await script.next()
        assert call.keys == [encode("b")]
        call.row(encode("b"), OK)
        call.finish()
        await task


async def test_last_departure_stops_only_unsent_readiness(script: Writes) -> None:
    cache = script.cache
    waiting = asyncio.Event()

    async def hold_first() -> None:
        if not waiting.is_set():
            waiting.set()
            await asyncio.Future()

    cache._session._wait_for_ready = hold_first
    async with cache.write_bundler(max_size=1, delay_millis=1) as b:
        old = asyncio.create_task(b.remove("old", deadline=asyncio.get_running_loop().time() + 60))
        await asyncio.wait_for(waiting.wait(), 1)
        old.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old
        async with asyncio.timeout(1):
            new = asyncio.create_task(b.put("new", 42))
            call = await script.next()
            assert call.keys == [encode("new")]
            call.finish()
            await new
        assert not b.closed
