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
from google.protobuf.wrappers_pb2 import BoolValue, BytesValue

from coherence import NamedQueue, Options, QueueLifecycleEvent, Session, pof
from coherence import queue_service_messages_v1_pb2 as queue
from coherence import request_timeout
from coherence._messaging import RemoteError, Stream, pack, unpack
from coherence.client import OperationNotSupportedError
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage, HeartbeatMessage, OptionalValue
from coherence.proxy_service_messages_v1_pb2 import InitResponse, ProxyRequest, ProxyResponse
from coherence.serialization import JSONSerializer, PofSerializer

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

    async def init(self, name: str = "QueueService", fmt: str = "pof") -> None:
        frame = await self.sent.get()
        assert frame.init.protocol == name
        assert frame.init.protocolVersion == frame.init.supportedProtocolVersion == 1
        assert frame.init.format == fmt and frame.init.scope == "tenant"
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


async def acquire_queue(session: Session, wire: Wire, identifier: int = 7, *, fmt: str = "json") -> NamedQueue[Any]:
    if fmt == "json":
        session._serializer = JSONSerializer()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        a = asyncio.create_task(session.get_queue("jobs"))
        b = asyncio.create_task(session.get_queue("jobs"))
        await wire.init(fmt=fmt)
        init = await wire.sent.get()
        request = unpack(init.message, queue.NamedQueueRequest())
        assert request.type == queue.EnsureQueue
        assert unpack(request.message, queue.EnsureQueueRequest()).queue == "jobs"
        wire.result(init.id, identifier)
        wire.respond(init.id, complete=Complete())
        result: NamedQueue[Any] = await a
        assert result is await b
        assert wire.sent.empty()
        return result


async def test_reject_unsupported_queue_before_send(session: Session) -> None:
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        with pytest.raises(ValueError):
            await session.get_queue(" ")
        session._handshake._protocol_version = 0
        with pytest.raises(OperationNotSupportedError):
            await session.get_topic("jobs")
        with pytest.raises(OperationNotSupportedError):
            await session.get_queue("jobs")
        with pytest.raises(OperationNotSupportedError):
            await session.get_paged_queue("jobs")
        stub.assert_not_called()


async def test_queue_rejection_release_and_kind(session: Session) -> None:
    wire = Wire()
    q = await acquire_queue(session, wire)
    with pytest.raises(ValueError):
        await session.get_paged_queue("jobs")
    with pytest.raises(ValueError):
        await q.offer(None)
    assert wire.sent.empty()
    offer = asyncio.create_task(q.offer(0))
    request = await wire.sent.get()
    wire.respond(
        request.id,
        message=pack(queue.NamedQueueResponse(queueId=7, message=pack(queue.QueueOfferResult(succeeded=False)))),
    )
    wire.respond(request.id, complete=Complete())
    assert await offer is False
    await q.release()
    await q.release()
    assert q.released and not q.destroyed
    with pytest.raises(RuntimeError):
        await q.poll()
    with pytest.raises(ValueError):
        await session.get_paged_queue("jobs")
    assert wire.sent.empty()


@pytest.mark.parametrize("success", [True, False])
async def test_queue_destroy_needs_terminal(session: Session, success: bool) -> None:
    wire = Wire()
    q = await acquire_queue(session, wire)
    task = asyncio.create_task(q.destroy())
    request = await wire.sent.get()
    wire.respond(0, message=pack(queue.NamedQueueResponse(queueId=7, type=queue.Destroyed)))
    while not q.destroyed:
        await asyncio.sleep(0)
    assert not task.done() and not wire.cancelled
    if success:
        wire.respond(request.id, complete=Complete())
        await task
    else:
        wire.respond(request.id, error=ErrorMessage(message="denied"))
        with pytest.raises(RemoteError, match="denied"):
            await task
    assert not q.active and q.destroyed
    assert wire.sent.empty() and wire.cancelled
    replacement = await acquire_queue(session, Wire())
    assert replacement.active and replacement is not q
    await q.release()
    assert replacement.active


@pytest.mark.parametrize("operation", ["offer", "poll", "destroy"])
@pytest.mark.parametrize("fmt", ["json", "pof"])
async def test_queue_interruption_never_replays(session: Session, operation: str, fmt: str) -> None:
    wire = Wire()
    q = await acquire_queue(session, wire, fmt=fmt)
    task = asyncio.create_task(q.offer("item") if operation == "offer" else getattr(q, operation)())
    request = await wire.sent.get()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    wire.respond(request.id, complete=Complete())
    await asyncio.sleep(0)
    assert q.active == (operation != "destroy")
    assert wire.sent.empty()
    await session.close()
    assert not q.active


async def test_failed_queue_ensure_leaves_no_placeholder(session: Session) -> None:
    session._serializer = JSONSerializer()
    wire = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        task = asyncio.create_task(session.get_queue("q"))
        await wire.init(fmt="json")
        request = await wire.sent.get()
        wire.respond(request.id, error=ErrorMessage(message="ensure refused"))
        with pytest.raises(RemoteError, match="ensure refused"):
            await task
        task = asyncio.create_task(session.get_paged_queue("q"))
        second = await wire.sent.get()
        wire.result(second.id)
        wire.respond(second.id, complete=Complete())
        assert (await task).paged
        assert wire.sent.empty()


@pytest.mark.parametrize("op", ["offer_head", "peek_tail", "poll_tail"])
async def test_fifo_has_no_deque_operations(session: Session, op: str) -> None:
    wire = Wire()
    q = await acquire_queue(session, wire)
    assert not hasattr(q, op)
    with pytest.raises(ValueError):
        await session.get_deque("jobs")
    assert wire.sent.empty()


async def test_deque_cancelled_tail_read_and_late_success(session: Session) -> None:
    session._serializer = JSONSerializer()
    wire = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        opening = asyncio.create_task(session.get_deque("jobs"))
        await wire.init(fmt="json")
        frame = await wire.sent.get()
        request = unpack(frame.message, queue.NamedQueueRequest())
        assert unpack(request.message, queue.EnsureQueueRequest()).type == queue.Deque
        wire.result(frame.id)
        wire.respond(frame.id, complete=Complete())
        q = await opening
        with pytest.raises(ValueError):
            await session.get_queue("jobs")
        with pytest.raises(ValueError):
            await q.offer_head(None)
        poll = asyncio.create_task(q.poll_tail())
        tail = await wire.sent.get()
        assert unpack(tail.message, queue.NamedQueueRequest()).type == queue.PollTail
        poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poll
        wire.result(tail.id)
        wire.respond(tail.id, complete=Complete())
        peek = asyncio.create_task(q.peek_head())
        next_frame = await wire.sent.get()
        assert unpack(next_frame.message, queue.NamedQueueRequest()).type == queue.PeekHead
        wire.respond(next_frame.id, error=ErrorMessage(message="read denied"))
        with pytest.raises(RemoteError, match="read denied"):
            await peek
        assert wire.sent.empty() and q.active
        await q.release()
        with pytest.raises(RuntimeError):
            await q.peek_tail()


async def test_pof_queue_payload_boundaries(session: Session) -> None:
    wire = Wire()
    session._serializer = PofSerializer(pof.PofContext())
    q = await acquire_queue(session, wire, fmt="pof")
    for bad in (None, object(), 1):
        with pytest.raises(ValueError):
            await q.offer(bad)
    assert wire.sent.empty()
    for value in (b"", bytes.fromhex("1564"), bytes.fromhex("154280"), bytes.fromhex("15939c010040")):
        read = asyncio.create_task(q.peek())
        key = (await wire.sent.get()).id
        row = OptionalValue(present=True, value=value)
        wire.respond(key, message=pack(queue.NamedQueueResponse(queueId=7, message=pack(row))))
        wire.respond(key, complete=Complete())
        with pytest.raises(ValueError):
            await read
    failed = asyncio.create_task(q.offer("valid"))
    token = (await wire.sent.get()).id
    wire.respond(token, error=ErrorMessage(message="conversion error"))
    with pytest.raises(RemoteError, match="conversion error"):
        await failed
    read = asyncio.create_task(q.poll())
    key = (await wire.sent.get()).id
    row = OptionalValue(present=True, value=bytes.fromhex("154201"))
    wire.respond(key, message=pack(queue.NamedQueueResponse(queueId=7, message=pack(row))))
    wire.respond(key, complete=Complete())
    assert await read == pof.Int64(1)
    await q.release()
    assert q.released and not wire.cancelled
    await session.close()
    assert wire.cancelled


@pytest.mark.parametrize("index", [0, -1, (1 << 53) + 1, (1 << 63) - 1, -(1 << 63) + 1, -(1 << 63)])
async def test_queue_position_and_boolean(session: Session, index: int) -> None:
    wire = Wire()
    q = await acquire_queue(session, wire)
    rejected = index == -(1 << 63)
    for insert in (q.append, q.offer):
        pending = asyncio.create_task(insert("job", ttl=0))
        frame = await wire.sent.get()
        request = unpack(frame.message, queue.NamedQueueRequest())
        assert request.queueId == 7 and request.type == queue.OfferTail
        assert unpack(request.message, BytesValue()).value == session._serializer.serialize("job")
        row = queue.QueueOfferResult(succeeded=True, index=index)
        wire.respond(frame.id, message=pack(queue.NamedQueueResponse(queueId=7, message=pack(row))))
        wire.respond(frame.id, complete=Complete())
        result = await pending
        if insert == q.offer:
            assert result is (not rejected)
        elif rejected:
            assert result is None
        else:
            assert type(result) is int and result == index


async def test_deque_expiry_and_rejection(session: Session) -> None:
    wire = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        opening = asyncio.create_task(session.get_deque("jobs"))
        await wire.init()
        frame = await wire.sent.get()
        wire.result(frame.id)
        wire.respond(frame.id, complete=Complete())
        q = await opening
    for insert, op, ttl in (
        (q.prepend, queue.ExtendedOfferHead, -1),
        (q.offer_head, queue.ExtendedOfferHead, 99),
        (q.offer_tail, queue.ExtendedOfferTail, -1),
        (q.append, queue.ExtendedOfferTail, (1 << 53) + 1),
    ):
        pending = asyncio.create_task(insert("job", ttl=ttl))
        frame = await wire.sent.get()
        request = unpack(frame.message, queue.NamedQueueRequest())
        assert request.type == op and request.queueId == 7
        row = unpack(request.message, queue.OfferRequest())
        assert row.value == session._serializer.serialize("job") and row.ttl == ttl
        denial = queue.QueueOfferResult(succeeded=False, index=17)
        wire.respond(frame.id, message=pack(queue.NamedQueueResponse(queueId=7, message=pack(denial))))
        wire.respond(frame.id, complete=Complete())
        assert await pending is (None if insert in (q.append, q.prepend) else False)
    pending = asyncio.create_task(q.prepend("job", ttl=1))
    request_id = (await wire.sent.get()).id
    success = queue.QueueOfferResult(succeeded=True, index=9)
    wire.respond(request_id, message=pack(queue.NamedQueueResponse(queueId=7, message=pack(success))))
    wire.respond(request_id, error=ErrorMessage(message="unsupported"))
    with pytest.raises(RemoteError, match="unsupported"):
        await pending
    assert q.active and wire.sent.empty()


async def test_offer_validation_and_readiness(session: Session) -> None:
    wire = Wire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        opening = asyncio.create_task(session.get_queue("old"))
        wire.respond((await wire.sent.get()).id, init=InitResponse(protocolVersion=1, version="14.1.2.0.10"))
        frame = await wire.sent.get()
        wire.result(frame.id)
        wire.respond(frame.id, complete=Complete())
        q = await opening
    invalid: list[Any] = [None, False, True, -2, 1.5, 1 << 63]
    for bad in invalid:
        with pytest.raises(ValueError):
            await q.offer("x", ttl=bad)
    for ttl in (1, -1):
        with pytest.raises(OperationNotSupportedError):
            await q.append("x", ttl=ttl)
    assert wire.sent.empty()
    for ready in (False, True):
        check = asyncio.create_task(q.is_ready())
        frame = await wire.sent.get()
        request = unpack(frame.message, queue.NamedQueueRequest())
        assert request.type == queue.IsReady and request.queueId == 7 and not request.HasField("message")
        wire.respond(frame.id, message=pack(queue.NamedQueueResponse(queueId=7, message=pack(BoolValue(value=ready)))))
        wire.respond(frame.id, complete=Complete())
        assert await check is ready and q.active


@pytest.mark.parametrize("end", ["destroy", "lost", "release"])
async def test_queue_local_lifecycle(session: Session, end: str) -> None:
    wire = Wire()
    q = await acquire_queue(session, wire)
    events: list[tuple[str, str]] = []
    for event in QueueLifecycleEvent:
        q.on(event, lambda name, e=event: events.append((name, e.name)))
    removed: list[str] = []
    q.on(QueueLifecycleEvent.TRUNCATED, removed.append)
    q.off(QueueLifecycleEvent.TRUNCATED, removed.append)
    for identifier, kind in ((8, queue.Truncated), (7, queue.QueueEvent), (7, queue.Truncated)):
        wire.respond(0, message=pack(queue.NamedQueueResponse(queueId=identifier, type=kind)))
    while not events:
        await asyncio.sleep(0)
    assert q.active and events == [("jobs", "TRUNCATED")] and not removed
    if end == "destroy":
        task = asyncio.create_task(q.destroy())
        request = await wire.sent.get()
        wire.respond(0, message=pack(queue.NamedQueueResponse(queueId=7, type=queue.Destroyed)))
        wire.respond(request.id, complete=Complete())
        await task
    elif end == "lost":
        wire.incoming.put_nowait(grpc.aio.EOF)
        while q.active:
            await asyncio.sleep(0)
    else:
        await q.release()
    await q.release()
    await session.close()
    await asyncio.sleep(0)
    assert events[1:] == [("jobs", "DESTROYED" if end == "destroy" else "RELEASED")]
    with pytest.raises(RuntimeError):
        await q.is_ready()
    with pytest.raises(RuntimeError):
        q.on(QueueLifecycleEvent.RELEASED, removed.append)
