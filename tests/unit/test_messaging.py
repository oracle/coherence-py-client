# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import grpc
import pytest
import pytest_asyncio

from coherence import Options, Session
from coherence import queue_service_messages_v1_pb2 as queue
from coherence import request_timeout
from coherence._messaging import RemoteError, Stream, pack
from coherence.client import OperationNotSupportedError
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage, HeartbeatMessage
from coherence.proxy_service_messages_v1_pb2 import InitResponse, ProxyRequest, ProxyResponse

pytestmark = pytest.mark.asyncio


class Wire:
    """A manually advanced bidirectional RPC. No scheduler timing assumptions."""

    def __init__(self) -> None:
        self.sent: asyncio.Queue[ProxyRequest] = asyncio.Queue()
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.writable = asyncio.Event()
        self.writable.set()
        self.cancelled = False

    async def write(self, frame: ProxyRequest) -> None:
        self.sent.put_nowait(frame)
        await self.writable.wait()

    async def read(self) -> Any:
        return await self.incoming.get()

    def cancel(self) -> None:
        self.cancelled = True

    def respond(self, key: int, **fields: Any) -> None:
        self.incoming.put_nowait(ProxyResponse(id=key, **fields))

    def result(self, key: int, target: int = 7) -> None:
        self.respond(key, message=pack(queue.NamedQueueResponse(queueId=target)))

    async def init(self, name: str = "QueueService") -> None:
        frame = await self.sent.get()
        assert frame.init.protocol == name
        assert frame.init.protocolVersion == frame.init.supportedProtocolVersion == 1
        assert frame.init.format == "pof" and frame.init.scope == "tenant"
        self.respond(frame.id, init=InitResponse(protocolVersion=1))


@pytest_asyncio.fixture
async def session() -> AsyncIterator[Session]:
    with patch("coherence.client.watch_channel_state", new_callable=AsyncMock):
        client = Session(Options(scope="tenant", ser_format="pof", request_timeout_seconds=2))
        client._handshake._protocol_version = 1
        try:
            async with asyncio.timeout(5):
                yield client
        finally:
            await client.close()


async def opened(session: Session, wire: Wire) -> Stream:
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        result = asyncio.create_task(session._messaging.open("QueueService"))
        await wire.init()
        stream = await result
        stub.assert_called_once_with(session.channel)
        return stream


async def test_lazy_shared_init_and_cancel_isolation(session: Session) -> None:
    wire = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        session._handshake._protocol_version = 0
        with pytest.raises(OperationNotSupportedError):
            await session._messaging.open("QueueService")
        stub.assert_not_called()
        session._handshake._protocol_version = 1
        callers = [asyncio.create_task(session._messaging.open("QueueService")) for _ in range(3)]
        await wire.init()
        callers[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await callers[0]
        assert await callers[1] is await callers[2]
        stub.return_value.subChannel.assert_called_once()
        assert not wire.cancelled


@pytest.mark.parametrize("failure", ["id", "version", "remote", "timeout", "eof", "close"])
async def test_failed_negotiation(session: Session, failure: str) -> None:
    wire = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        async with request_timeout(0.1 if failure == "timeout" else 2):
            ready = asyncio.create_task(session._messaging.open("TopicService"))
            init = await wire.sent.get()
            expected: type[Exception] = ConnectionError
            if failure == "close":
                await session.close()
            elif failure == "timeout":
                expected = TimeoutError
            elif failure == "remote":
                wire.respond(init.id, error=ErrorMessage(message="unsupported"))
                expected = RemoteError
            elif failure == "eof":
                wire.incoming.put_nowait(grpc.aio.EOF)
            else:
                wire.respond(
                    init.id + int(failure == "id"), init=InitResponse(protocolVersion=int(failure != "version"))
                )
            with pytest.raises(expected):
                await ready
        assert wire.cancelled
        assert stub.return_value.subChannel.call_count == 1
    if not session.closed:
        assert not (await opened(session, Wire())).closed


async def test_reordered_results_lifecycle_and_error(session: Session) -> None:
    wire = Wire()
    stream = await opened(session, wire)
    stream._last_id = 2**53
    events: list[Any] = []
    stream.on_event = events.append
    size = asyncio.create_task(stream.call("Size", 7))
    destroy = asyncio.create_task(stream.call("Destroy", 7))
    a, b = await wire.sent.get(), await wire.sent.get()
    assert b.id == a.id + 1 == 2**53 + 2
    wire.respond(0, heartbeat=HeartbeatMessage())
    wire.respond(0, message=pack(queue.NamedQueueResponse(type=queue.Destroyed, queueId=7)))
    wire.result(a.id)
    wire.respond(b.id, error=ErrorMessage(message="rejected"))
    with pytest.raises(RemoteError, match="rejected"):
        await destroy
    assert [e.queueId for e in events] == [7]
    assert not size.done()
    wire.respond(a.id, complete=Complete())
    assert (await size).queueId == 7
    assert not stream._pending and stream._bytes == 0


async def test_cancel_while_sending_and_queued(session: Session) -> None:
    wire = Wire()
    stream = await opened(session, wire)
    wire.writable.clear()
    sending = asyncio.create_task(stream.call("Size", 7))
    a = await wire.sent.get()
    async with request_timeout(0.02):
        with pytest.raises(TimeoutError):
            await stream.call("Destroy", 7)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    following = asyncio.create_task(stream.call("Size", 7))
    wire.writable.set()
    b = await wire.sent.get()
    assert b.id == a.id + 2
    wire.result(a.id)
    wire.respond(a.id, complete=Complete())
    wire.result(b.id)
    wire.respond(b.id, complete=Complete())
    assert (await following).queueId == 7
    assert wire.sent.empty() and not wire.cancelled


async def test_loss_and_reopen_do_not_replay(session: Session) -> None:
    wire = Wire()
    old = await opened(session, wire)
    topic = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = topic
        task = asyncio.create_task(session._messaging.open("TopicService"))
        await topic.init("TopicService")
        other = await task
    calls = [asyncio.create_task(old.call("Destroy", i + 1)) for i in range(2)]
    for _ in calls:
        await wire.sent.get()
    wire.incoming.put_nowait(grpc.aio.EOF)
    for call in calls:
        with pytest.raises(ConnectionError):
            await call
    assert old.closed and not other.closed
    new_wire = Wire()
    current = await opened(session, new_wire)
    with pytest.raises(ConnectionError):
        await old.call("Destroy", 7)
    assert new_wire.sent.empty()
    pending = asyncio.create_task(current.call("Size", 7))
    await new_wire.sent.get()
    await session.close()
    with pytest.raises(ConnectionError):
        await pending
    assert all(w.cancelled for w in (wire, topic, new_wire))
    assert not session._messaging._tasks
    with pytest.raises(RuntimeError):
        await session._messaging.open("QueueService")


@pytest.mark.parametrize("failure", ["missing", "wrong-target", "duplicate", "error", "oversized"])
async def test_invalid_result_or_error_after_message(session: Session, failure: str) -> None:
    wire = Wire()
    stream = await opened(session, wire)
    op = asyncio.create_task(stream.call("Size", 7))
    key = (await wire.sent.get()).id
    with patch("coherence._messaging._MAX_BYTES", 1 if failure == "oversized" else 8192):
        if failure != "missing":
            wire.result(key, 8 if failure == "wrong-target" else 7)
        if failure == "duplicate":
            wire.result(key)
        if failure == "error":
            wire.respond(key, error=ErrorMessage(message="failed after payload"))
        else:
            wire.respond(key, complete=Complete())
        with pytest.raises({"error": RemoteError, "oversized": BufferError}.get(failure, ValueError)):
            await op
    assert not stream._pending and not stream._bytes


async def test_limit_before_dispatch(session: Session) -> None:
    wire = Wire()
    stream = await opened(session, wire)
    with patch("coherence._messaging._MAX_BYTES", 1), pytest.raises(BufferError):
        await stream.call("Size", 7)
    with patch("coherence._messaging._MAX_PENDING", 1):
        first = asyncio.create_task(stream.call("Destroy", 7))
        identifier = (await wire.sent.get()).id
        with pytest.raises(BufferError):
            await stream.call("Size", 7)
        wire.respond(identifier, complete=Complete())
        assert await first is None
    assert wire.sent.empty()
