# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise unary CacheService replies through the shared v1 stream reader."""

import asyncio
from typing import Any, AsyncIterator

import pytest
import pytest_asyncio
from google.protobuf.message import Message
from google.protobuf.wrappers_pb2 import BoolValue, BytesValue, Int32Value

from coherence.cache_service_messages_v1_pb2 import NamedCacheResponse, ResponseType
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue, OptionalValue
from coherence.processor import Processors
from coherence.proxy_service_messages_v1_pb2 import ProxyResponse
from tests.unit.test_subscriptions import Wire

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def wire() -> AsyncIterator[Wire]:
    transport = Wire(1)
    try:
        yield transport
        transport.check_idle()
    finally:
        await transport.close()


def reply(
    payload: Message | None = None, *, cache: int = 1, kind: ResponseType = ResponseType.Message
) -> NamedCacheResponse:
    envelope = NamedCacheResponse(cacheId=cache, type=kind)
    if payload is not None:
        envelope.message.Pack(payload)
    return envelope


def send(wire: Wire, request: int, *messages: Message, complete: bool = True) -> None:
    for message in messages:
        row = ProxyResponse(id=request)
        row.message.Pack(message)
        wire.inbox.put_nowait(row)
    if complete:
        terminal = ProxyResponse(id=request)
        terminal.complete.SetInParent()
        wire.inbox.put_nowait(terminal)


async def start(wire: Wire, dispatcher: Any) -> asyncio.Task[None]:
    task = asyncio.create_task(dispatcher.dispatch(wire.handler))
    assert (await asyncio.wait_for(wire.writes.get(), 1)).id == dispatcher.id
    return task


@pytest.mark.parametrize(
    "operation,rows",
    [
        ("size_request", []),
        ("size_request", [reply(Int32Value(value=42)), reply(Int32Value(value=99))]),
        ("size_request", [reply(BoolValue(value=True))]),
        ("size_request", [reply(Int32Value(value=42), cache=2)]),
        ("size_request", [reply(Int32Value(value=42), kind=ResponseType.Destroyed)]),
        ("size_request", [Int32Value(value=42)]),
        ("is_empty_request", [reply(Int32Value(value=1))]),
        ("is_empty_request", [reply()]),
        ("clear_request", [reply(BoolValue())]),
    ],
)
async def test_bad_response_only_fails_its_request(wire: Wire, operation: str, rows: list[Message]) -> None:
    factory = wire.manager.request_factory
    bad = getattr(factory, operation)()
    other = factory.size_request()
    pending = await start(wire, bad)
    sibling = await start(wire, other)
    send(wire, bad.id, *rows)
    send(wire, bad.id, reply(Int32Value(value=101)))  # Late data and a second Complete.
    send(wire, other.id, reply(Int32Value(), cache=0))
    with pytest.raises(ValueError):
        await pending
    await sibling
    assert other.result() == 0
    ready = factory.is_ready_request()
    reuse = await start(wire, ready)
    send(wire, ready.id, reply(BoolValue()))
    await reuse
    assert ready.result() is False


@pytest.mark.parametrize(
    "rows",
    [[], [reply(cache=0)], [reply(cache=-1)], [reply(cache=7), reply(cache=8)], [reply(Int32Value(value=7), cache=7)]],
)
async def test_ensure_requires_one_assigned_cache_id(wire: Wire, rows: list[Message]) -> None:
    factory = wire.manager.request_factory
    bad = factory.ensure_request("events")
    pending = await start(wire, bad)
    send(wire, bad.id, *rows)
    with pytest.raises(ValueError):
        await pending
    good = factory.ensure_request("events")
    retry = await start(wire, good)
    send(wire, good.id, reply(cache=17))
    await retry
    assert good.result() == 17


@pytest.mark.parametrize("init", [True, False])
async def test_unexpected_envelope_cannot_acknowledge_a_request(wire: Wire, init: bool) -> None:
    clear = wire.manager.request_factory.clear_request()
    pending = await start(wire, clear)
    malformed = ProxyResponse(id=clear.id)
    if init:
        malformed.init.protocolVersion = 1
    wire.inbox.put_nowait(malformed)
    send(wire, clear.id)
    with pytest.raises(ValueError, match="envelope"):
        await pending


async def test_cancellation_after_result_retires_only_that_request(wire: Wire) -> None:
    factory = wire.manager.request_factory
    first = factory.size_request()
    pending = await start(wire, first)
    send(wire, first.id, reply(Int32Value(value=12)), complete=False)
    other = factory.size_request()
    sibling = await start(wire, other)
    heartbeat = ProxyResponse(id=other.id)
    heartbeat.heartbeat.SetInParent()
    wire.inbox.put_nowait(heartbeat)
    send(wire, other.id, reply(Int32Value(value=42)))
    await sibling
    assert other.result() == 42
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert first.id not in wire.handler._observers
    send(wire, first.id)
    followup = factory.size_request()
    task = await start(wire, followup)
    send(wire, followup.id, reply(Int32Value(value=73)))
    await task
    assert followup.result() == 73
    with pytest.raises(RuntimeError):
        first.result()


@pytest.mark.parametrize("provisional", [False, True])
async def test_matching_terminal_controls_success(wire: Wire, provisional: bool) -> None:
    factory = wire.manager.request_factory
    size = factory.size_request()
    pending = await start(wire, size)
    if provisional:
        send(wire, size.id, reply(Int32Value(value=42)), complete=False)
    # A sibling ACK proves any earlier provisional result has been read.
    clear = factory.clear_request()
    sibling = await start(wire, clear)
    send(wire, clear.id)
    await sibling
    assert not pending.done()
    with pytest.raises(RuntimeError):
        size.result()
    error = ProxyResponse(id=size.id)
    error.error.message = "operation rejected"
    wire.inbox.put_nowait(error)
    with pytest.raises(Exception, match="operation rejected"):
        await pending
    with pytest.raises(Exception, match="operation rejected"):
        size.result()


async def test_null_result_is_a_row_and_still_requires_complete(wire: Wire) -> None:
    factory = wire.manager.request_factory
    for op, payload in [
        (factory.get_request("a"), OptionalValue(present=False)),
        (factory.put_request("a", "value"), BytesValue()),
        (factory.invoke_request("a", Processors.extract()), BinaryKeyAndValue(key=wire.serializer.serialize_key("a"))),
    ]:
        pending = await start(wire, op)
        send(wire, op.id, reply(payload))
        await pending
        assert op.result() is None
    duplicate = factory.get_request("a")
    pending = await start(wire, duplicate)
    send(wire, duplicate.id, reply(OptionalValue()), reply(OptionalValue()))
    with pytest.raises(ValueError, match="Multiple results"):
        await pending

    missing = factory.invoke_request("a", Processors.extract())
    pending = await start(wire, missing)
    send(wire, missing.id)
    with pytest.raises(ValueError):
        await pending
