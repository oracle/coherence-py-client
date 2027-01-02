# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from typing import Any
from unittest.mock import patch

import grpc
import pytest
from google.protobuf.wrappers_pb2 import BytesValue, Int32Value

from coherence import Aggregators, Extractors, Filters
from coherence import cache_service_messages_v1_pb2 as pb
from coherence import pof, request_timeout
from coherence._messaging import RemoteError, pack, unpack
from coherence.client import NamedCacheClientV1, OperationNotSupportedError
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage
from coherence.comparator import InverseComparator
from coherence.proxy_service_messages_v1_pb2 import InitResponse
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_messaging import Wire
from tests.unit.test_near_invalidation import session

pytestmark = pytest.mark.asyncio


@pytest.fixture
def source() -> Any:
    client = session()
    client.scope = "orders"
    return NamedCacheClientV1("totals", client, JSONSerializer())


async def start(wire: Wire, expected: int) -> int:
    init = await wire.sent.get()
    assert init.init.protocol == "CacheService"
    assert init.init.scope == "orders"
    assert init.init.format == "json"
    assert init.init.protocolVersion == 2
    assert init.init.supportedProtocolVersion == 1
    wire.respond(init.id, init=InitResponse(protocolVersion=2))
    ensure = await wire.sent.get()
    request = unpack(ensure.message, pb.NamedCacheRequest())
    assert request.type == pb.EnsureCache
    assert not request.HasField("cacheId")
    assert unpack(request.message, pb.EnsureCacheRequest()).cache == "totals"
    wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=37)))
    wire.respond(ensure.id, complete=Complete())
    call = await wire.sent.get()
    assert len({call.id, ensure.id, init.id}) == 3
    request = unpack(call.message, pb.NamedCacheRequest())
    assert request.cacheId == 37
    assert request.type == pb.ContinuousAggregation
    body = unpack(request.message, pb.ContinuousAggregationRequest())
    assert body.operation == expected
    codec = JSONSerializer()
    assert body.filter == codec.serialize_control(Filters.always())
    assert body.aggregator == codec.serialize_control(Aggregators.count())
    return call.id


async def test_frozen_shared_definition(source: Any) -> None:
    predicate = Filters.always()
    definition = source.continuous_aggregation(Aggregators.count(), predicate)
    old_id = source.cache_id
    async with asyncio.timeout(3):
        with patch("coherence.continuous.ProxyServiceStub") as stub:
            for method, op in [(definition.register, 1), (definition.query, 3), (definition.remove, 2)]:
                wire = Wire()
                stub.return_value.subChannel.return_value = wire
                task = asyncio.create_task(method())
                key = await start(wire, op)
                wire.respond(0, message=pack(pb.NamedCacheResponse(cacheId=37, type=pb.Truncated)))
                if op == 3:
                    wire.respond(key, message=pack(pb.NamedCacheResponse(message=pack(BytesValue(value=b"\x150")))))
                await asyncio.sleep(0)
                assert not task.done()
                wire.respond(key, complete=Complete())
                assert await task == (0 if op == 3 else None)
                assert wire.cancelled
                assert wire.sent.empty()
            assert stub.call_count == 3
            assert source.cache_id == old_id


@pytest.mark.parametrize(
    "bad", ["missing", "duplicate", "type", "target", "body", "envelope", "id", "error", "eof", "ack"]
)
async def test_malformed_or_failed_operation(source: Any, bad: str) -> None:
    wire = Wire()
    definition = source.continuous_aggregation(Aggregators.count())
    async with asyncio.timeout(3):
        with patch("coherence.continuous.ProxyServiceStub") as stub:
            stub.return_value.subChannel.return_value = wire
            task = asyncio.create_task(definition.register() if bad == "ack" else definition.query())
            key = await start(wire, 1 if bad == "ack" else 3)
            result = pb.NamedCacheResponse(cacheId=37, message=pack(BytesValue(value=b"\x151")))
            if bad == "target":
                result.cacheId = 49
            if bad == "type":
                result.type = pb.MapEvent
            if bad == "body":
                result.message.CopyFrom(pack(Int32Value(value=1)))
            if bad != "missing":
                wire.respond(key + int(bad == "id"), message=pack(Complete() if bad == "envelope" else result))
            if bad == "duplicate":
                wire.respond(key, message=pack(result))
            error: type[Exception] = ValueError
            if bad == "error":
                wire.respond(key, error=ErrorMessage(message="denied"))
                error = RemoteError
            elif bad == "eof":
                wire.incoming.put_nowait(grpc.aio.EOF)
                error = ConnectionError
            else:
                wire.respond(key, complete=Complete())
            with pytest.raises(error):
                await task
            assert wire.cancelled
            assert wire.sent.empty()


@pytest.mark.parametrize("end", ["downgrade", "cancel", "timeout", "release"])
async def test_interrupted_stream(source: Any, end: str) -> None:
    wire = Wire()
    with patch("coherence.continuous.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        async with asyncio.timeout(3), request_timeout(0.1 if end == "timeout" else 2):
            task = asyncio.create_task(source.continuous_aggregation(Aggregators.count()).register())
            if end == "downgrade":
                init = await wire.sent.get()
                wire.respond(init.id, init=InitResponse(protocolVersion=1))
                with pytest.raises(OperationNotSupportedError):
                    await task
            else:
                await start(wire, 1)
                if end == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif end == "release":
                    await source.release()
                    assert wire.cancelled
                    wire.incoming.put_nowait(grpc.aio.EOF)
                    with pytest.raises(ConnectionError):
                        await task
                else:
                    with pytest.raises(TimeoutError):
                        await task
            assert wire.cancelled
            assert wire.sent.empty()
            stub.assert_called_once_with(source.session.channel)


async def test_unsupported_definition(source: Any) -> None:
    with patch("coherence.continuous.ProxyServiceStub") as stub:
        for unsupported in (
            Aggregators.top(5),
            Aggregators.decimal_min("weight"),
            Aggregators.decimal_max("weight"),
            Aggregators.long_sum("weight"),
            Aggregators.double_max("weight"),
            Aggregators.min("weight", InverseComparator()),
            Aggregators.max("weight", InverseComparator()),
        ):
            with pytest.raises(ValueError, match="Unsupported continuous"):
                source.continuous_aggregation(unsupported)
        restricted = Filters.for_keys(Filters.always(), ["a"])
        with pytest.raises(ValueError, match="predicate"):
            source.continuous_aggregation(Aggregators.count(), restricted)
        stub.assert_not_called()


@pytest.mark.parametrize("value", [pof.Int64(9007199254740993), None, "transport-null"])
async def test_pof_long_sum_shared_definition(value: Any) -> None:
    client = session()
    client.scope = "orders"
    client.format = "pof"
    codec = PofSerializer()
    source = NamedCacheClientV1("totals", client, codec)
    agent = Aggregators.long_sum(Extractors.identity())
    definition = source.continuous_aggregation(agent)
    wire = Wire()
    async with asyncio.timeout(3):
        with patch("coherence.continuous.ProxyServiceStub") as stub:
            stub.return_value.subChannel.return_value = wire
            task = asyncio.create_task(definition.query())
            init = await wire.sent.get()
            assert init.init.format == "pof" and init.init.protocolVersion == 2
            wire.respond(init.id, init=InitResponse(protocolVersion=2))
            ensure = await wire.sent.get()
            wire.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=37)))
            wire.respond(ensure.id, complete=Complete())
            request = await wire.sent.get()
            body = unpack(unpack(request.message, pb.NamedCacheRequest()).message, pb.ContinuousAggregationRequest())
            assert body.aggregator == codec.serialize_control(agent)
            assert body.filter == codec.serialize_control(Filters.always()) and body.operation == 3
            data = b"" if value == "transport-null" else codec.serialize(value)
            wire.respond(
                request.id, message=pack(pb.NamedCacheResponse(cacheId=37, message=pack(BytesValue(value=data))))
            )
            await asyncio.sleep(0)
            assert not task.done()
            wire.respond(request.id, complete=Complete())
            result = await task
            expected = None if value == "transport-null" else value
            assert result == expected and type(result) is type(expected)
            assert wire.cancelled
