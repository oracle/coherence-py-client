# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Advance discovery, dispatch and lifecycle independently on real request objects."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import grpc
import pytest
import pytest_asyncio
from google.protobuf.wrappers_pb2 import BytesValue, Int32Value

from coherence import (
    Aggregators,
    CacheOperationOutcomeUnknown,
    CapabilityError,
    CapabilityState,
    ExtendOptions,
    Options,
    Transport,
    VerifiedV1Expiry,
)
from coherence import cache_service_messages_v1_pb2 as pb
from coherence._expiry import CacheServiceInfo
from coherence._messaging import RemoteError, pack, unpack
from coherence.client import NamedCacheClient, NamedCacheClientV1, NamedMap
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage
from coherence.event import MapLifecycleEvent
from coherence.proxy_service_messages_v1_pb2 import InitResponse
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_messaging import Wire
from tests.unit.test_near_invalidation import session

pytestmark = pytest.mark.asyncio
MEMBER = bytes(range(32))
GUARD = bytes(range(16))


@pytest_asyncio.fixture(autouse=True)
async def budget() -> AsyncIterator[None]:
    async with asyncio.timeout(3):
        yield


def source(*, guarded: bool = False, pof: bool = False, legacy: bool = False) -> Any:
    owner = session()
    owner.transport = Transport.GRPC
    owner.format = "pof" if pof else "json"
    owner.options = Options(
        ser_format=owner.format,
        request_timeout_seconds=2,
        verified_v1_expiry=[VerifiedV1Expiry(MEMBER.hex(), bulk=True, conditional=True)],
        guarded_cache_operations=guarded,
    )
    cache = (NamedCacheClient if legacy else NamedCacheClientV1)(
        "orders", owner, PofSerializer() if pof else JSONSerializer()
    )
    if not legacy:
        cache.cache_id = cache._request_factory.cache_id = 17
        cache._stream_handler._expiry = CacheServiceInfo._v1(MEMBER, owner.options.verified_v1_expiry)
    return cache


@pytest.fixture
def rpc() -> Iterator[Wire]:
    with patch("coherence.capabilities.ProxyServiceStub") as stub:
        wire = Wire()
        stub.return_value.subChannel.return_value = wire
        yield wire


async def opened(wire: Wire, version: int = 4, member: bytes = MEMBER) -> None:
    init = await wire.sent.get()
    assert (init.init.protocol, init.init.protocolVersion, init.init.supportedProtocolVersion) == ("CacheService", 4, 1)
    wire.respond(init.id, init=InitResponse(protocolVersion=version, proxyMemberUuid=member))
    ensure = await wire.sent.get()
    body = unpack(ensure.message, pb.NamedCacheRequest())
    assert body.type == pb.EnsureCache
    assert not body.HasField("cacheId")
    assert unpack(body.message, pb.EnsureCacheRequest()).cache == "orders"
    wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=37)))
    wire.respond(ensure.id, complete=Complete())


async def probe(wire: Wire, operations: list[int]) -> int:
    frame = await wire.sent.get()
    body = unpack(frame.message, pb.NamedCacheRequest())
    assert body.type == pb.CacheCapabilities
    assert body.cacheId == 37
    assert list(unpack(body.message, pb.CacheCapabilitiesRequest()).operations) == operations
    return frame.id


def report(
    wire: Wire, request: int, operations: list[int], states: list[int] | None = None, *, complete: bool = True
) -> None:
    states = [1] * len(operations) if states is None else states
    rows = [
        pb.CacheCapability(operation=op, state=state, guard=GUARD if state == 1 else b"")
        for op, state in zip(operations, states)
    ]
    wire.respond(
        request,
        message=pack(pb.NamedCacheResponse(cacheId=37, message=pack(pb.CacheCapabilitiesResponse(results=rows)))),
    )
    if complete:
        wire.respond(request, complete=Complete())


async def guarded(wire: Wire, operation: int, payload: Any) -> tuple[int, Any]:
    request = await probe(wire, [operation])
    report(wire, request, [operation])
    frame = await wire.sent.get()
    body = unpack(frame.message, pb.NamedCacheRequest())
    assert body.type == pb.ExecuteGuarded
    assert body.cacheId == 37
    wrapped = unpack(body.message, pb.GuardedCacheRequest())
    assert wrapped.operation == operation
    assert wrapped.guard == GUARD
    return frame.id, unpack(wrapped.message, payload)


async def test_ordered_immutable_report_waits_for_complete_and_never_exposes_guard(rpc: Wire) -> None:
    cache = source()
    ids = [2, 1, 4, 5, 0xFFFFFFFE]
    task = asyncio.create_task(cache.probe_capabilities(*ids))
    await opened(rpc)
    request = await probe(rpc, ids)
    report(rpc, request, ids, [1, 3, 2, 2, 0], complete=False)
    await asyncio.sleep(0)
    assert not task.done()
    rpc.respond(request, complete=Complete())
    result = await task
    assert [r.operation for r in result] == ids
    assert [r.effective for r in result] == [
        CapabilityState.SUPPORTED,
        CapabilityState.UNAVAILABLE,
        CapabilityState.UNSUPPORTED,
        CapabilityState.UNSUPPORTED,
        CapabilityState.UNKNOWN,
    ]
    assert result[0].client_supported
    assert result[0].protocol_supported
    assert result[0].deployment_allowed
    assert result[0].grpc_cache_version == 4
    assert result[0].serializer == "json"
    assert not result[-1].client_supported
    assert not result[-1].protocol_supported
    assert not result[-1].deployment_allowed
    assert not hasattr(result[0], "guard")
    with pytest.raises(FrozenInstanceError):
        result[0].effective = CapabilityState.UNKNOWN
    assert rpc.cancelled
    assert not cache._capability_calls
    assert rpc.sent.empty()


@pytest.mark.parametrize("ids", [(), (0,), (-1,), (True,), (1.0,), ("1",), (1, 1), (2**32,), tuple(range(1, 34))])
async def test_invalid_ids_before_stream_or_readiness(ids: tuple[Any, ...]) -> None:
    cache = source()
    with patch("coherence.capabilities.ProxyServiceStub") as stub:
        with pytest.raises(ValueError):
            await cache.probe_capabilities(*ids)
        stub.assert_not_called()
        cache.session._wait_for_ready.assert_not_called()


@pytest.mark.parametrize("version", [1, 2, 3])
async def test_old_stream_has_no_effective_evidence_and_no_probe(rpc: Wire, version: int) -> None:
    cache = source()
    task = asyncio.create_task(cache.probe_capabilities(1, 2, 4))
    await opened(rpc, version)
    rows = await task
    assert [r.protocol_supported for r in rows] == [version >= 3, True, version >= 2]
    assert all(r.effective is CapabilityState.UNKNOWN for r in rows)
    assert rpc.sent.empty()
    assert rpc.cancelled


@pytest.mark.parametrize(
    "bad",
    [
        "cache0",
        "cache",
        "kind",
        "body",
        "missing",
        "duplicate",
        "order",
        "extra",
        "state",
        "short",
        "unsupported-guard",
        "id",
        "two",
        "eof",
        "error-after-data",
    ],
)
async def test_invalid_report_is_atomic(rpc: Wire, bad: str) -> None:
    cache = source()
    task = asyncio.create_task(cache.probe_capabilities(1, 2))
    await opened(rpc)
    request = await probe(rpc, [1, 2])
    rows = [pb.CacheCapability(operation=i, state=1, guard=GUARD) for i in (1, 2)]
    if bad == "missing":
        rows.pop()
    if bad == "duplicate":
        rows[1].operation = 1
    if bad == "order":
        rows.reverse()
    if bad == "extra":
        rows.append(pb.CacheCapability(operation=3))
    if bad == "state":
        rows[0].state = 20
    if bad == "short":
        rows[0].guard = GUARD[:-1]
    if bad == "unsupported-guard":
        rows[0].state = 2
    reply = pb.NamedCacheResponse(
        cacheId=0 if bad == "cache0" else 99 if bad == "cache" else 37,
        type=pb.MapEvent if bad == "kind" else pb.Message,
        message=pack(Int32Value(value=1) if bad == "body" else pb.CacheCapabilitiesResponse(results=rows)),
    )
    rpc.respond(request + int(bad == "id"), message=pack(reply))
    if bad == "two":
        rpc.respond(request, message=pack(reply))
    if bad == "eof":
        rpc.incoming.put_nowait(grpc.aio.EOF)
    elif bad == "error-after-data":
        rpc.respond(request, error=ErrorMessage(message="late"))
    else:
        rpc.respond(request, complete=Complete())
    with pytest.raises((ValueError, ConnectionError)):
        await task
    assert rpc.cancelled
    assert rpc.sent.empty()
    assert not cache._capability_calls


@pytest.mark.parametrize("change", ["truncate-ack", "gap", "destroy", "release", "rebind", "cache-id", "notice"])
async def test_report_cannot_survive_generation_change(rpc: Wire, change: str) -> None:
    cache = source()
    task = asyncio.create_task(cache.probe_capabilities(2))
    await opened(rpc)
    request = await probe(rpc, [2])
    report(rpc, request, [2], complete=False)
    if change == "truncate-ack":
        cache._invalidate_pages()
    elif change == "gap":
        for handler in tuple(cache._events_manager._gap_handlers):
            handler()
    elif change in ("destroy", "release"):
        cache._internal_emitter.emit(
            (MapLifecycleEvent.DESTROYED if change == "destroy" else MapLifecycleEvent.RELEASED).value, cache.name
        )
    elif change == "rebind":
        cache._stream_handler._stream = object()
    elif change == "cache-id":
        cache.cache_id = 99
    else:
        rpc.respond(0, message=pack(pb.NamedCacheResponse(cacheId=37, type=pb.Truncated)))
    rpc.respond(request, complete=Complete())
    with pytest.raises(ConnectionError):
        await task
    assert rpc.cancelled
    assert not cache._capability_calls


@pytest.mark.parametrize("state", [0, 2, 3])
async def test_guard_refusal_never_dispatches_mutation(rpc: Wire, state: int) -> None:
    cache = source(guarded=True)
    task = asyncio.create_task(cache.put_all({"k": 1}, ttl=-1))
    await opened(rpc)
    request = await probe(rpc, [2])
    report(rpc, request, [2], [state])
    with pytest.raises(CapabilityError) as error:
        await task
    assert error.value.operation == 2
    assert error.value.state == state
    assert rpc.sent.empty()
    assert rpc.cancelled


@pytest.mark.parametrize("conditional", [False, True])
@pytest.mark.parametrize("encoded", [False, True])
async def test_guarded_expiry_preserves_original_payload(rpc: Wire, conditional: bool, encoded: bool) -> None:
    cache = source(guarded=True, pof=encoded)
    view = cache.encoded() if encoded else cache
    value = None
    if encoded:
        from coherence import PofFrame

        value = PofFrame(cache._serializer.serialize(None))
    task = asyncio.create_task(
        view.put_if_absent("k", value, ttl=-1) if conditional else view.put_all({"k": value}, ttl=-1)
    )
    await opened(rpc)
    request, payload = await guarded(
        rpc, 3 if conditional else 2, pb.PutRequest() if conditional else pb.PutAllRequest()
    )
    assert payload.ttl == -1
    key, data = (payload.key, payload.value) if conditional else (payload.entries[0].key, payload.entries[0].value)
    assert key == cache._serializer.serialize_key("k")
    assert data == cache._serializer.serialize(None)
    if conditional:
        rpc.respond(request, message=pack(pb.NamedCacheResponse(message=pack(BytesValue(value=b"")))))
    rpc.respond(request, complete=Complete())
    assert await task is None
    assert cache.cache_id == 17
    assert rpc.cancelled


@pytest.mark.parametrize("failure", ["cancel", "eof", "wrong-id", "remote"])
async def test_sent_mutation_outcomes_are_distinct(rpc: Wire, failure: str) -> None:
    cache = source(guarded=True)
    task = asyncio.create_task(cache.put_all({"k": 77}, ttl=-1))
    await opened(rpc)
    request, _ = await guarded(rpc, 2, pb.PutAllRequest())
    if failure == "cancel":
        task.cancel()
    elif failure == "eof":
        rpc.incoming.put_nowait(grpc.aio.EOF)
    elif failure == "remote":
        rpc.respond(request, error=ErrorMessage(message="denied"))
    else:
        rpc.respond(request + 1, complete=Complete())
    expected = (
        asyncio.CancelledError
        if failure == "cancel"
        else RemoteError if failure == "remote" else CacheOperationOutcomeUnknown
    )
    with pytest.raises(expected) as error:
        await task
    if failure == "cancel":
        assert isinstance(error.value.__cause__, CacheOperationOutcomeUnknown)
    if failure in ("eof", "wrong-id"):
        assert error.value.__cause__ is not None
    assert rpc.sent.empty()
    assert rpc.cancelled


async def test_dedicated_expiry_proxy_must_also_be_allowlisted(rpc: Wire) -> None:
    cache = source(guarded=True)
    task = asyncio.create_task(cache.put_all({"k": 1}, ttl=600))
    await opened(rpc, member=b"x" * 32)
    with pytest.raises(ValueError, match="unverified"):
        await task
    assert rpc.sent.empty()
    assert rpc.cancelled


@pytest.mark.parametrize("method,operation", [("register", 1), ("query", 3), ("remove", 2)])
async def test_maintained_definition_uses_its_own_guard(rpc: Wire, method: str, operation: int) -> None:
    cache = source(guarded=True)
    definition = cache.continuous_aggregation(Aggregators.count())
    task = asyncio.create_task(getattr(definition, method)())
    await opened(rpc)
    request, payload = await guarded(rpc, 4, pb.ContinuousAggregationRequest())
    assert payload.operation == operation
    assert payload.filter == definition._filter
    assert payload.aggregator == definition._agent
    if method == "query":
        rpc.respond(request, message=pack(pb.NamedCacheResponse(message=pack(BytesValue(value=b"\x150")))))
    rpc.respond(request, complete=Complete())
    assert await task == (0 if method == "query" else None)
    assert rpc.cancelled
    assert rpc.sent.empty()


@pytest.mark.parametrize("version", [0, 10, 11, 13])
async def test_native_and_v0_reports_never_infer_effective_support(version: int) -> None:
    cache = (
        source(legacy=True)
        if version == 0
        else SimpleNamespace(
            active=True,
            session=SimpleNamespace(
                closed=False,
                transport=Transport.EXTEND,
                format="pof",
                capabilities=SimpleNamespace(extend_named_cache_version=version),
            ),
        )
    )
    with patch("coherence.capabilities.ProxyServiceStub") as stub:
        rows = await NamedMap.probe_capabilities(cache, 1, 2, 4, 5)
        assert all(r.effective is CapabilityState.UNKNOWN for r in rows)
        assert not rows[0].protocol_supported
        assert rows[1].protocol_supported
        assert rows[2].protocol_supported == (version >= 13)
        stub.assert_not_called()


async def test_option_validation_and_legacy_nonzero_refusal() -> None:
    assert Options().guarded_cache_operations is False
    with pytest.raises(TypeError):
        Options(guarded_cache_operations=1)
    with pytest.raises(ValueError):
        Options(
            transport=Transport.EXTEND,
            ser_format="pof",
            extend=ExtendOptions(port=1234, plaintext=True),
            guarded_cache_operations=True,
        )
    cache = source(guarded=True, legacy=True)
    with pytest.raises(CapabilityError):
        await cache.put_all({"k": 1}, ttl=-1)
    with pytest.raises(CapabilityError):
        await cache.put_if_absent("k", 1, ttl=100)


async def test_each_page_probes_on_cursor_stream_but_release_is_ordinary() -> None:
    from coherence.comparator import SafeComparator
    from tests.unit.test_ordered_pages import page

    cache = source(guarded=True)
    with patch("coherence.ordered_pages.ProxyServiceStub") as stub:
        wire = Wire()
        stub.return_value.subChannel.return_value = wire
        pages = cache.ordered_pages(1, target="entry", comparator=SafeComparator())
        first = asyncio.create_task(anext(pages))
        await opened(wire)
        key, query = await guarded(wire, 1, pb.QueryPageRequest())
        definition = query.open
        wire.respond(key, message=pack(pb.NamedCacheResponse(cacheId=37, message=pack(page(cache, definition)))))
        wire.respond(key, complete=Complete())
        assert [(v.key, v.value) for v in await first] == [("a", None)]
        second = asyncio.create_task(anext(pages))
        key, query = await guarded(wire, 1, pb.QueryPageRequest())
        assert query.WhichOneof("operation") == "continuation"
        wire.respond(
            key, message=pack(pb.NamedCacheResponse(cacheId=37, message=pack(page(cache, definition, 1, True))))
        )
        wire.respond(key, complete=Complete())
        release = await wire.sent.get()
        body = unpack(release.message, pb.NamedCacheRequest())
        assert body.type == pb.QueryPage
        assert body.cacheId == 37
        assert unpack(body.message, pb.QueryPageRequest()).releaseQueryId == definition.queryId
        wire.respond(release.id, complete=Complete())
        assert [(v.key, v.value) for v in await second] == [("a", "x")]
        assert stub.call_count == 1
        assert wire.cancelled


@pytest.mark.parametrize("stage", ["probe", "sent"])
async def test_bundle_cancellation_is_per_caller_and_claim(rpc: Wire, stage: str) -> None:
    from coherence import WriteOutcomeUnknown

    cache = source(guarded=True)
    async with cache.write_bundler(max_size=2, delay_millis=500) as bundle:
        first = asyncio.create_task(bundle.put("a", 77, ttl=-1))
        second = asyncio.create_task(bundle.put("b", 79, ttl=-1))
        await opened(rpc)
        request = await probe(rpc, [2])
        if stage == "probe":
            first.cancel()
            with pytest.raises(asyncio.CancelledError) as error:
                await first
            assert error.value.__cause__ is None
        report(rpc, request, [2])
        sent = await rpc.sent.get()
        wrapped = unpack(unpack(sent.message, pb.NamedCacheRequest()).message, pb.GuardedCacheRequest())
        body = unpack(wrapped.message, pb.PutAllRequest())
        assert [cache._serializer.deserialize(row.key) for row in body.entries] == (
            ["b"] if stage == "probe" else ["a", "b"]
        )
        if stage == "sent":
            first.cancel()
            with pytest.raises(asyncio.CancelledError) as error:
                await first
            assert isinstance(error.value.__cause__, WriteOutcomeUnknown)
        assert not second.done()
        assert not rpc.cancelled
        rpc.respond(sent.id, complete=Complete())
        await second
        assert not bundle.closed
        assert rpc.cancelled
        assert rpc.sent.empty()


async def test_bundle_denial_before_claim_leaves_worker_available(rpc: Wire) -> None:
    cache = source(guarded=True)
    async with cache.write_bundler(max_size=1, delay_millis=1) as bundle:
        first = asyncio.create_task(bundle.put("a", 77, ttl=600))
        await opened(rpc)
        request = await probe(rpc, [2])
        report(rpc, request, [2], [3])
        with pytest.raises(CapabilityError):
            await first
        assert not bundle.closed
        assert rpc.sent.empty()


async def test_cancel_before_guard_has_no_unknown_mutation_cause(rpc: Wire) -> None:
    cache = source(guarded=True)
    task = asyncio.create_task(cache.put_all({"k": 77}, ttl=-1))
    await opened(rpc)
    await probe(rpc, [2])
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as error:
        await task
    assert error.value.__cause__ is None
    assert rpc.sent.empty()
    assert rpc.cancelled


async def test_rpc_cancellation_is_not_caller_task_cancellation() -> None:
    class CancelWire(Wire):
        def cancel(self) -> None:
            super().cancel()
            self.incoming.put_nowait(asyncio.CancelledError())

        async def read(self) -> Any:
            result = await super().read()
            if isinstance(result, BaseException):
                raise result
            return result

    cache = source()
    wire = CancelWire()
    with patch("coherence.capabilities.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        task = asyncio.create_task(cache.probe_capabilities(2))
        await opened(wire)
        await probe(wire, [2])
        cache._invalidate_pages()
        with pytest.raises(ConnectionError) as error:
            await task
        assert isinstance(error.value.__cause__, asyncio.CancelledError)
        assert not task.cancelled()
        assert not cache._capability_calls
