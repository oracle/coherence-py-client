# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Scripted GetAll responses with independent control of rows and terminal status."""

import asyncio
from contextvars import ContextVar
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from coherence import CacheOptions, NearCacheOptions, ReadResult
from coherence import cache_service_messages_v1_pb2 as pb
from coherence import request_timeout
from coherence._messaging import pack, unpack
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue, CollectionOfBytesValues, Complete
from coherence.proxy_service_messages_v1_pb2 import InitResponse
from coherence.serialization import JSONSerializer
from tests.unit.test_messaging import Wire
from tests.unit.test_near_invalidation import session

pytestmark = pytest.mark.asyncio
encode = JSONSerializer().serialize
caller = ContextVar("caller", default="none")


class Call:
    def __init__(self, keys: list[bytes], observer: Any = None, metadata: Any = None):
        self.keys = keys
        self.observer = observer
        self.metadata = metadata
        self.context = caller.get()
        self.closed = asyncio.Event()
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()

    def row(self, key: bytes, value: bytes) -> None:
        entry = BinaryKeyAndValue(key=key, value=value)
        if self.observer:
            self.observer._next(pb.NamedCacheResponse(cacheId=23, message=pack(entry)))
        else:
            self.incoming.put_nowait(entry)

    def finish(self, error: Exception | None = None) -> None:
        if self.observer:
            if error:
                self.observer._err(error)
            else:
                self.observer._done()
        else:
            self.incoming.put_nowait(error)

    async def __aiter__(self) -> AsyncIterator[Any]:
        while (frame := await self.incoming.get()) is not None:
            if isinstance(frame, Exception):
                raise frame
            yield frame

    def cancel(self) -> None:
        self.closed.set()


class Script:
    def __init__(self, cache: Any):
        self.cache = cache
        self.calls: asyncio.Queue[Call] = asyncio.Queue()
        if isinstance(cache, NamedCacheClientV1):
            cache._request_factory.cache_id = 23
            cache._stream_handler.send_proxy_request = self.v1
        else:
            cache._client_stub.getAll = self.v0

    def v0(self, request: Any, metadata: Any) -> Call:
        assert request.cache == "bundle" and request.format == "json"
        call = Call(list(request.key), metadata=metadata)
        self.calls.put_nowait(call)
        return call

    async def v1(self, request: Any) -> None:
        msg = unpack(request.message, pb.NamedCacheRequest())
        assert msg.type == pb.GetAll and msg.cacheId == 23
        data = unpack(msg.message, CollectionOfBytesValues())
        observer = self.cache._stream_handler._observers[request.id]
        call = Call(list(data.values), observer)
        observer._on_terminal = lambda failed: call.cancel()
        self.calls.put_nowait(call)

    async def next(self) -> Call:
        return await asyncio.wait_for(self.calls.get(), 1)


@pytest_asyncio.fixture(params=[NamedCacheClient, NamedCacheClientV1], ids=["v0", "v1"])
async def script(request: Any) -> AsyncIterator[Script]:
    options = CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units=10))
    cache = request.param("bundle", session(), JSONSerializer(), options)
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    try:
        yield Script(cache)
    finally:
        if cache.active:
            await cache.release()
        assert not cache._bundlers
        if isinstance(cache, NamedCacheClientV1):
            assert not cache._stream_handler._observers


async def test_wire_keys_deduplicate_and_detach(script: Script) -> None:
    cache = script.cache
    async with cache.read_bundler(max_size=6, delay_millis=5000) as b:
        tasks = [asyncio.create_task(b.get(k)) for k in (True, 1, "λ", "λ", "missing", "null")]
        rpc = await script.next()
        assert rpc.keys == list(map(encode, [True, 1, "λ", "missing", "null"]))
        rpc.row(encode("null"), encode(None))
        rpc.row(b"\x15" + '"λ"'.encode(), encode({"a": [1]}))
        rpc.row(encode(1), encode(0))
        rpc.row(encode(True), encode(False))
        await asyncio.sleep(0)
        assert not any(t.done() for t in tasks)
        rpc.finish()
        boolean, integer, first, second, absent, null = await asyncio.gather(*tasks)
        assert boolean.value is False and type(integer.value) is int and integer.value == 0
        assert absent == ReadResult(False, None) and null == ReadResult(True, None)
        first.value["a"].append(2)
        assert second.value == {"a": [1]}
    assert b.closed and cache.active and not cache.near_cache_stats.size


async def test_sealed_batch_ignores_late_callers(script: Script) -> None:
    async with script.cache.read_bundler(max_size=2, delay_millis=1) as b:
        early = asyncio.create_task(b.get("a"))
        old = await script.next()
        old.row(encode("a"), encode(1))
        late = asyncio.create_task(b.get("a"))
        new = await script.next()
        new.row(encode("a"), encode(2))
        new.finish()
        assert (await late).value == 2 and not early.done()
        old.finish()
        assert (await early).value == 1


@pytest.mark.parametrize("problem", ["duplicate", "unsolicited", "missing_value", "terminal"])
async def test_batch_failure_discards_successes(script: Script, problem: str) -> None:
    async with script.cache.read_bundler(max_size=2, delay_millis=5000) as b:
        tasks = [asyncio.create_task(b.get(k)) for k in ("a", "b")]
        rpc = await script.next()
        rpc.row(encode("a"), encode("success"))
        if problem == "terminal":
            rpc.finish(ValueError("denied"))
        elif problem == "missing_value":
            rpc.row(encode("b"), b"")
        else:
            rpc.row(b'\x15"\\u0061"' if problem == "duplicate" else encode("c"), encode(1))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(r, ValueError) for r in results)
        assert rpc.closed.is_set() and script.calls.empty()
        assert not script.cache.near_cache_stats.size


async def test_decode_failure_is_local(script: Script) -> None:
    async with script.cache.read_bundler(max_size=2, delay_millis=5000) as b:
        good, bad = (asyncio.create_task(b.get(k)) for k in ("good", "bad"))
        rpc = await script.next()
        rpc.row(encode("bad"), b"\x15\xff")
        rpc.row(encode("good"), encode("ok"))
        rpc.finish()
        assert (await good).value == "ok"
        with pytest.raises(UnicodeDecodeError):
            await bad


async def test_cancel_collecting_ready_and_in_flight(script: Script) -> None:
    cache = script.cache
    async with cache.read_bundler(max_size=2, delay_millis=5000) as b:
        collecting = asyncio.create_task(b.get("withdrawn"))
        await asyncio.sleep(0)
        collecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await collecting
        assert b._pending is None and not b._active

        held = asyncio.Event()
        cache.session._wait_for_ready = AsyncMock(side_effect=held.wait)
        early = asyncio.create_task(b.get("early"))
        live = asyncio.create_task(b.get("kept"))
        await asyncio.sleep(0)
        early.cancel()
        with pytest.raises(asyncio.CancelledError):
            await early
        held.set()
        rpc = await script.next()
        assert rpc.keys == [encode("kept")]
        live.cancel()
        with pytest.raises(asyncio.CancelledError):
            await live
        await asyncio.wait_for(rpc.closed.wait(), 1)

        a, c = (asyncio.create_task(b.get("same")) for _ in range(2))
        rpc = await script.next()
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        assert not rpc.closed.is_set()
        rpc.row(encode("same"), encode(3))
        rpc.finish()
        assert (await c).value == 3
        assert script.calls.empty()


async def test_deadlines_do_not_cross_callers(script: Script) -> None:
    loop = asyncio.get_running_loop()
    async with script.cache.read_bundler(max_size=2, delay_millis=5000) as b:
        with pytest.raises(TimeoutError):
            await b.get("expired", deadline=loop.time() - 1)
        async with request_timeout(0.01):
            with pytest.raises(TimeoutError):
                await b.get("expired")
        assert not b._active and script.calls.empty()
        token = caller.set("private")
        try:
            async with request_timeout(0.08):
                short = asyncio.create_task(b.get("a"))
        finally:
            caller.reset(token)
        long = asyncio.create_task(b.get("b"))
        rpc = await script.next()
        assert rpc.context == "none"
        with pytest.raises(TimeoutError):
            await short
        assert not rpc.closed.is_set()
        rpc.row(encode("a"), encode(7))
        rpc.row(encode("b"), encode(9))
        rpc.finish()
        assert (await long).value == 9


@pytest.mark.parametrize("retire", ["bundler", "cache"])
async def test_lifetime(script: Script, retire: str) -> None:
    cache = script.cache
    b = cache.read_bundler(max_size=2, delay_millis=5000)
    tasks = [asyncio.create_task(b.get(k)) for k in ("a", "b", "c")]
    rpc = await script.next()
    if retire == "cache":
        await cache.release()
    else:
        await asyncio.gather(b.close(), b.close())
        assert cache.active
    assert b.closed
    for t in tasks:
        with pytest.raises(RuntimeError, match="closed"):
            await t
    await asyncio.wait_for(rpc.closed.wait(), 1)
    with pytest.raises(RuntimeError):
        await b.get("d")
    assert script.calls.empty()


async def test_invalid_options(script: Script) -> None:
    for size, delay in [(0, 2), (1025, 1), (True, 1), (1, 0), (1, False), (1, 2**31)]:
        with pytest.raises(ValueError):
            script.cache.read_bundler(max_size=size, delay_millis=delay)
    assert not script.cache._bundlers


async def test_isolated_metadata(script: Script) -> None:
    cache = script.cache
    async with cache.read_bundler(max_size=2, delay_millis=5000) as b:
        common = asyncio.create_task(b.get("public"))
        headers = (("x-private", "a"), ("x-private-bin", b"bytes"))
        if isinstance(cache, NamedCacheClientV1):
            with patch("coherence.bundle.ProxyServiceStub") as stub:
                async with asyncio.timeout(2):
                    for _ in range(2):
                        wire = Wire()
                        stub.return_value.subChannel.return_value = wire
                        task = asyncio.create_task(b.get("private", metadata=headers))
                        init = await wire.sent.get()
                        assert init.init.protocolVersion == 1
                        wire.respond(init.id, init=InitResponse(protocolVersion=1))
                        ensure = await wire.sent.get()
                        assert unpack(ensure.message, pb.NamedCacheRequest()).type == pb.EnsureCache
                        wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=71)))
                        wire.respond(ensure.id, complete=Complete())
                        request = await wire.sent.get()
                        msg = unpack(request.message, pb.NamedCacheRequest())
                        assert msg.cacheId == 71 and msg.type == pb.GetAll
                        assert list(unpack(msg.message, CollectionOfBytesValues()).values) == [encode("private")]
                        wire.respond(request.id, complete=Complete())
                        assert not (await task).present and wire.cancelled
                        stub.return_value.subChannel.assert_called_with(
                            metadata=headers, wait_for_ready=cache.session._ready_enabled
                        )
                assert stub.return_value.subChannel.call_count == 2
        else:
            separate = [asyncio.create_task(b.get("private", metadata=headers)) for _ in range(2)]
            for _ in range(2):
                rpc = await script.next()
                assert rpc.keys == [encode("private")] and rpc.metadata == headers
                rpc.finish()
            assert all(not r.present for r in await asyncio.gather(*separate))
        assert not common.done()
        other = asyncio.create_task(b.get("other"))
        rpc = await script.next()
        assert rpc.keys == [encode("public"), encode("other")] and rpc.metadata is None
        rpc.finish()
        await asyncio.gather(common, other)


async def test_key_snapshot_and_no_near_hit(script: Script) -> None:
    cache = script.cache
    cache._get_remote = AsyncMock(return_value="resident")
    assert await cache.get("a") == "resident"
    key = {"id": 1, "tenant": "west"}
    original = encode(key)
    async with cache.read_bundler(max_size=3, delay_millis=5000) as b:
        first = asyncio.create_task(b.get(key))
        await asyncio.sleep(0)
        key["tenant"] = "east"
        second = asyncio.create_task(b.get(key))
        third = asyncio.create_task(b.get("a"))
        rpc = await script.next()
        assert rpc.keys == [original, encode(key), encode("a")]
        rpc.row(encode("a"), encode("server"))
        rpc.row(original, encode("west"))
        rpc.finish()
        assert (await first).value == "west"
        assert not (await second).present
        assert (await third).value == "server"
        assert await cache.get("a") == "resident"
        cache._get_remote.assert_awaited_once()


async def test_cancelled_readiness_sends_nothing(script: Script) -> None:
    entered = asyncio.Event()

    async def wait() -> None:
        entered.set()
        await asyncio.Event().wait()

    script.cache.session._wait_for_ready = wait
    async with script.cache.read_bundler(max_size=1, delay_millis=1) as b:
        t = asyncio.create_task(b.get("cancel"))
        await asyncio.wait_for(entered.wait(), 1)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    assert not b._active and script.calls.empty()


@pytest.mark.parametrize("wrong", ["type", "id", "envelope"])
async def test_invalid_v1_envelope(wrong: str) -> None:
    cache: Any = NamedCacheClientV1("bundle", session(), JSONSerializer())
    script = Script(cache)
    async with cache.read_bundler(max_size=1, delay_millis=1) as b:
        task = asyncio.create_task(b.get("a"))
        call = await script.next()
        reply = pb.NamedCacheResponse(
            cacheId=24 if wrong == "id" else 23, type=pb.Destroyed if wrong == "type" else pb.Message
        )
        if wrong != "envelope":
            reply.message.CopyFrom(pack(BinaryKeyAndValue(key=encode("a"), value=encode(1))))
        call.observer._next(reply)
        call.finish()
        with pytest.raises(ValueError):
            await task
        assert not cache._stream_handler._observers
    await cache.release()
