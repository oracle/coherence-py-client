# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import CacheOptions, NearCacheOptions, Options, Session
from coherence import _pof as pof
from coherence import serialization
from coherence.cache_service_messages_v1_pb2 import MapEventMessage, NamedCacheResponse
from coherence.client import OperationNotSupportedError, StreamHandler, _Handshake, _initialize_subchannel
from coherence.common_messages_v1_pb2 import OptionalValue
from coherence.event import MapEvent, SessionLifecycleEvent
from coherence.proxy_service_messages_v1_pb2 import InitResponse, ProxyRequest, ProxyResponse
from coherence.serialization import JSONSerializer, PofSerializer, SerializerRegistry
from coherence.util import NamedCacheRequest, RequestFactory, RequestFactoryV1, V1PutRequest


def test_serializer_selection() -> None:
    assert Options().format == "json"
    first = SerializerRegistry.serializer("json")
    second = SerializerRegistry.serializer("json")
    assert first is not second
    assert isinstance(first, JSONSerializer)
    assert set(SerializerRegistry.instance().serializers) == {"json", "pof"}
    native = SerializerRegistry.serializer("pof")
    assert isinstance(native, PofSerializer)
    assert native.serialize(pof.Int64(1)) == b"\x15\x42\x01"
    assert first.serialize(1) == b"\x151"
    with pytest.raises(pof.PofError):
        native.deserialize(first.serialize(1))
    with pytest.raises(pof.UnsupportedType):
        native.serialize(1)
    with pytest.raises(ValueError, match="No serializer registered"):
        Session(Options(ser_format="unknown"))


def test_previous_values_and_presence() -> None:
    serializer = PofSerializer()
    factory = RequestFactoryV1("accounts", 1, "", serializer, lambda: 1.0)
    account = pof.UserType(10002, 2, ((0, "Ada"), (1, pof.Int64(42)), (2, "EUR")))
    data = serializer.serialize(account)
    response = NamedCacheResponse()
    for previous in [b"", data]:
        response.message.Pack(BytesValue(value=previous))
        put = factory.put_request("a", account)
        put._next(response)
        put._done()
        assert put.result() == (account if previous else None)

    for present in [False, True]:
        response.message.Pack(OptionalValue(present=present, value=data))
        get: Any = factory.get_request("a")
        get._next(response)
        get._done()
        assert get.result() == (account if present else None)

    response.message.Pack(OptionalValue(present=True, value=b""))
    with pytest.raises(pof.FramingError):
        factory.get_request("a")._next(response)
    with pytest.raises(ValueError, match="BytesValue"):
        factory.put_request("a", account)._next(response)


def test_v0_requests_and_event_values() -> None:
    serializer = PofSerializer()
    factory = RequestFactory("records", "tenant", serializer)
    key = pof.Int64(1)
    put = factory.put_request(key, "value")
    event = factory.map_listener_request(True, key=key)
    for request in [put, factory.get_request(key), factory.map_event_subscribe(), event, factory.page_request(b"next")]:
        assert (request.scope, request.format) == ("tenant", "pof")
    assert put.key == event.key == b"\x15\x42\x01"
    assert put.value == pof.encode("value")
    message = MapEventMessage(id=1, key=put.key, newValue=put.value)
    inserted: MapEvent[Any, Any] = MapEvent(MagicMock(), message, serializer)
    assert (inserted.key, inserted.old, inserted.new) == (key, None, "value")
    message = MapEventMessage(id=3, key=put.key, oldValue=put.value)
    deleted: MapEvent[Any, Any] = MapEvent(MagicMock(), message, serializer)
    assert (deleted.key, deleted.old, deleted.new) == (key, "value", None)


def wire(response: Any) -> MagicMock:
    stream = MagicMock()
    stream.write = AsyncMock()
    replies: asyncio.Queue[Any] = asyncio.Queue()
    replies.put_nowait(response)
    stream.replies = replies
    stream.read = replies.get
    return stream


@pytest.mark.asyncio
async def test_independent_handshake_cache_and_reconnect() -> None:
    async def check(format_name: str, scope: str) -> None:
        settings = Options(scope=scope, ser_format=format_name)
        session = Session(settings)
        settings._scope = "changed"
        settings._ser_format = "changed"
        reply = ProxyResponse(id=2, init=InitResponse(protocolVersion=1, version="26.10"))
        probe, first, reconnect = wire(reply), wire(reply), wire(reply)
        try:
            stub: Any = session.channel
            stub.subChannel.side_effect = [probe, first, reconnect]
            await session._handshake.handshake()
            handler = StreamHandler(session, MagicMock(), MagicMock())
            try:
                assert await handler.stream is first
                handler._stream = None
                assert await handler.stream is reconnect
            finally:
                await handler.close()
            for stream in [probe, first, reconnect]:
                request: ProxyRequest = stream.write.await_args.args[0]
                assert (request.init.scope, request.init.format) == (scope, format_name)
            assert session._serializer.format == format_name
        finally:
            await session.close()

    with (
        patch("coherence.client.grpc.aio.insecure_channel") as channel,
        patch("coherence.client.ProxyServiceStub", side_effect=lambda connection: connection),
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
    ):
        channel.side_effect = [MagicMock(close=AsyncMock()), MagicMock(close=AsyncMock())]
        await asyncio.gather(check("json", "first"), check("pof", "second"))


@pytest.mark.asyncio
async def test_rejected_init_is_not_protocol_fallback() -> None:
    rejected = ProxyResponse(id=2)
    rejected.error.message = "serializer rejected"
    stream = wire(rejected)
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as channel,
        patch("coherence.client.ProxyServiceStub") as stub,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
    ):
        channel.return_value.close = AsyncMock()
        stub.return_value.subChannel.return_value = stream
        with pytest.raises(RuntimeError, match="pof.*serializer rejected"):
            await Session.create(Options(ser_format="pof"))
        channel.return_value.close.assert_awaited_once()
        stream.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_invalid_init_and_unsupported_transport() -> None:
    session = MagicMock(format="pof", scope="tenant", options=Options())
    for response in [grpc.aio.EOF, ProxyResponse(id=2), ProxyResponse(id=2, init=InitResponse(protocolVersion=2))]:
        with pytest.raises((ConnectionError, RuntimeError)):
            await _initialize_subchannel(session, wire(response))

    for status in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.INTERNAL):
        stream = wire(None)
        stream.write.side_effect = grpc.aio.AioRpcError(status, grpc.aio.Metadata(), grpc.aio.Metadata())
        with patch("coherence.client.ProxyServiceStub") as stub:
            stub.return_value.subChannel.return_value = stream
            probe = _Handshake(session)
            if status == grpc.StatusCode.UNIMPLEMENTED:
                await probe.handshake()
                assert probe.protocol_version == 0
            else:
                with pytest.raises(RuntimeError, match="Unexpected error"):
                    await probe.handshake()
            stream.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_invalid_pof_response_only_fails_its_request() -> None:
    session = MagicMock(format="pof", scope="", options=Options())
    handler = StreamHandler(session, MagicMock(), MagicMock())
    stream = wire(ProxyResponse(id=2, init=InitResponse(protocolVersion=1)))
    handler._proxy_stub = MagicMock()
    handler._proxy_stub.subChannel.return_value = stream
    factory = RequestFactoryV1("records", 7, "", PofSerializer(), lambda: 1.0)

    async def read_value(data: bytes) -> object:
        dispatcher: Any = factory.get_request("a")
        message = NamedCacheResponse(cacheId=7)
        message.message.Pack(OptionalValue(present=True, value=data))
        frame = ProxyResponse(id=dispatcher.id)
        frame.message.Pack(message)
        complete = ProxyResponse(id=dispatcher.id)
        complete.complete.SetInParent()
        stream.replies.put_nowait(frame)
        stream.replies.put_nowait(complete)
        await dispatcher.dispatch(handler)
        return dispatcher.result()

    try:
        with pytest.raises(pof.FramingError):
            await read_value(b"not POF")
        assert await read_value(pof.encode(pof.Int64(43))) == pof.Int64(43)
        assert not handler._observers
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_failed_cache_is_not_reopened_on_reconnect() -> None:
    rejected = ProxyResponse(id=2)
    rejected.error.message = "unknown scope"
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as channel,
        patch("coherence.client.ProxyServiceStub") as stub,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
    ):
        channel.return_value.close = AsyncMock()
        stub.return_value.subChannel.side_effect = lambda **kwargs: wire(rejected)
        session = Session(Options(ser_format="pof", scope="missing"))
        session._handshake._protocol_version = 1
        try:
            with pytest.raises(OperationNotSupportedError, match="POF near caches"):
                await session.get_cache("orders", CacheOptions(near_cache_options=NearCacheOptions(high_units=5)))
            stub.return_value.subChannel.assert_not_called()
            for _ in range(2):
                with pytest.raises(RuntimeError, match="unknown scope"):
                    await session.get_cache("orders")
            assert not session._caches
            for event in (SessionLifecycleEvent.DISCONNECTED, SessionLifecycleEvent.RECONNECTED):
                assert not session._emitter.listeners(event.value)
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_close_during_init_cannot_start_a_reader() -> None:
    session = MagicMock(format="pof", scope="", options=Options())
    handler = StreamHandler(session, MagicMock(), MagicMock())
    stream = wire(ProxyResponse(id=2, init=InitResponse(protocolVersion=1)))
    handler._proxy_stub = MagicMock()
    handler._proxy_stub.subChannel.return_value = stream

    async def close_while_opening(request: ProxyRequest) -> None:
        await handler.close()

    stream.write.side_effect = close_while_opening
    with pytest.raises(ConnectionError, match="closed"):
        await handler.stream
    stream.cancel.assert_called_once()
    assert handler._stream is None
    assert not handler._background_tasks


@pytest.mark.asyncio
async def test_rejected_cache_subchannel_is_closed() -> None:
    session = MagicMock(format="pof", scope="orders", options=Options())
    handler = StreamHandler(session, MagicMock(), MagicMock())
    rejected = ProxyResponse(id=2)
    rejected.error.message = "unknown scope"
    stream = wire(rejected)
    handler._proxy_stub = MagicMock()
    handler._proxy_stub.subChannel.return_value = stream
    try:
        with pytest.raises(RuntimeError, match="unknown scope"):
            await handler.stream
        stream.cancel.assert_called_once()
        assert handler._stream is None
        assert not handler._background_tasks
    finally:
        await handler.close()


@pytest.mark.asyncio
async def test_scoped_json_aliases_survive_reconnect() -> None:
    @dataclass
    class Order:
        order_id: int

    @dataclass
    class Replacement:
        order_id: int

    def scoped(scope: str, field: str) -> Session:
        serialization.proxy(scope)(Order)
        serialization.mappings({"order_id": field})(Order)
        return Session(Options(scope=scope))

    async def check(session: Session, scope: str, field: str) -> None:
        serializer = session._serializer
        reply = ProxyResponse(id=2, init=InitResponse(protocolVersion=1, version="26.10"))
        first, reconnect = wire(reply), wire(reply)
        stub: Any = session.channel
        stub.subChannel.side_effect = [first, reconnect]
        factory = RequestFactoryV1("orders", 1, session.scope, serializer, lambda: 1.0)
        handler = StreamHandler(session, factory, MagicMock())
        try:
            for stream in (first, reconnect):
                assert await handler.stream is stream
                init = stream.write.await_args.args[0].init
                assert (init.scope, init.format) == (scope, "json")
                put = factory.put_request(Order(1), Order(2))
                handler.register_observer(put)
                await handler.send_proxy_request(put._request)
                handler.deregister_observer(put)
                request, payload = NamedCacheRequest(), V1PutRequest()
                assert stream.write.await_args.args[0].message.Unpack(request)
                assert request.message.Unpack(payload)
                assert json.loads(payload.key[1:]) == {"@class": scope, field: 1}
                assert json.loads(payload.value[1:]) == {"@class": scope, field: 2}
                legacy = RequestFactory("orders", session.scope, serializer)
                listener = legacy.map_listener_request(True, key=Order(1))
                assert (listener.scope, listener.format, listener.key) == (scope, "json", payload.key)
                event: MapEvent[Any, Any] = MapEvent(
                    MagicMock(), MapEventMessage(id=1, key=payload.key, newValue=payload.value), serializer
                )
                assert (event.key, event.new) == (Order(1), Order(2))
                if stream is first:
                    handler._stream = None
        finally:
            await handler.close()

    with (
        patch.dict(serialization._type_to_alias),
        patch.dict(serialization._alias_to_type),
        patch.dict(serialization._attribute_mappings),
        patch.dict(serialization._attribute_mappings_rev),
        patch("coherence.client.grpc.aio.insecure_channel") as channel,
        patch("coherence.client.ProxyServiceStub", side_effect=lambda connection: connection),
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
    ):
        channel.side_effect = [MagicMock(close=AsyncMock()), MagicMock(close=AsyncMock())]
        east = scoped("east", "orderId")
        west = scoped("west", "id")
        try:
            # Rebind the original alias and change the fields before either channel opens.
            serialization.proxy("east")(Replacement)
            serialization.mappings({"order_id": "later"})(Order)
            assert JSONSerializer().restore_to_object({"@class": "east", "order_id": 3}) == Replacement(3)
            await asyncio.gather(check(east, "east", "orderId"), check(west, "west", "id"))
        finally:
            await east.close()
            await west.close()
