# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from google.protobuf.empty_pb2 import Empty
from google.protobuf.wrappers_pb2 import Int32Value

from coherence import (
    CommitStatus,
    NamedTopic,
    Options,
    Publisher,
    Session,
    Subscriber,
    TopicPosition,
    pof,
    request_timeout,
)
from coherence import topic_service_messages_v1_pb2 as pb
from coherence._messaging import RemoteError, pack, unpack
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage
from coherence.serialization import PofSerializer
from coherence.topic import _acknowledge
from tests.pof_types import Account, NewAccount, new_context, old_context
from tests.unit.test_messaging import Wire


class TopicWire(Wire):
    async def request(self, op: str, target: int = 0) -> tuple[int, Any]:
        frame = await asyncio.wait_for(self.sent.get(), 2)
        request = unpack(frame.message, pb.TopicServiceRequest())
        assert request.type == pb.TopicServiceRequestType.Value(op)
        assert request.proxyId == target
        return frame.id, request.message

    def answer(self, key: int, target: int, payload: Any = None) -> None:
        row = pb.TopicServiceResponse(proxyId=target)
        if payload is not None:
            row.message.CopyFrom(pack(payload))
        self.respond(key, message=pack(row))
        self.respond(key, complete=Complete())

    async def ensure(self, fmt: str = "json") -> None:
        await self.init("TopicService", fmt=fmt)
        key, body = await self.request("EnsureTopic")
        assert unpack(body, pb.EnsureTopicRequest()).topic == "news"
        self.answer(key, 3)


@pytest_asyncio.fixture
async def topic(request: pytest.FixtureRequest) -> AsyncIterator[NamedTopic[str]]:
    wire = TopicWire()
    with (
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
        patch("coherence._messaging.ProxyServiceStub") as stub,
    ):
        stub.return_value.subChannel.return_value = wire
        fmt = getattr(request, "param", "json")
        ctx = old_context() if fmt == "pof" else None
        session = Session(Options(scope="tenant", ser_format=fmt, pof_context=ctx, request_timeout_seconds=2))
        session._handshake._protocol_version = 1
        try:
            task = asyncio.create_task(session.get_topic("news"))
            await wire.ensure(session.format)
            result = await task
            assert result is await session.get_topic("news")
            yield result
        finally:
            await session.close()


async def publisher(topic: NamedTopic[str], wire: TopicWire) -> Publisher[str]:
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        task = asyncio.create_task(topic.create_publisher(channel=1))
        await wire.ensure(topic._session.format)
        key, body = await wire.request("EnsurePublisher")
        assert unpack(body, pb.EnsurePublisherRequest()).topic == "news"
        wire.answer(key, 7, pb.EnsurePublisherResponse(proxyId=7, channelCount=2, maxBatchSize=16777216))
        return await task


def item(offset: int) -> pb.PublishedValueStatus:
    position = pb.TopicPosition(position=pack(pb.PagedPosition(page=2**53 + 1, offset=offset)))
    return pb.PublishedValueStatus(position=position)


def test_partial_and_full_publish() -> None:
    full = _acknowledge(pb.PublishResult(channel=1, status=pb.TopicFull), 1, 1)
    assert full.topic_full
    assert not full.successful
    assert full.accepted_count == 0
    result = _acknowledge(pb.PublishResult(channel=1, acceptedCount=1, valueStatus=[item(9)]), 1, 2)
    assert not result.successful
    assert result.accepted_count == 1
    assert result.submitted_count == 2
    assert result.statuses[0].position == TopicPosition(2**53 + 1, 9)


@pytest.mark.parametrize(
    "bad",
    [
        pb.PublishResult(channel=2),
        pb.PublishResult(status=99),
        pb.PublishResult(acceptedCount=1),
        pb.PublishResult(acceptedCount=2, valueStatus=[item(0), item(1)]),
        pb.PublishResult(acceptedCount=1, valueStatus=[pb.PublishedValueStatus()]),
        pb.PublishResult(acceptedCount=1, valueStatus=[pb.PublishedValueStatus(position=pb.TopicPosition())]),
    ],
)
def test_reject_malformed_publish(bad: pb.PublishResult) -> None:
    with pytest.raises(ValueError):
        _acknowledge(bad, 0, 1)


@pytest.mark.asyncio
async def test_publication_order_and_close(topic: NamedTopic[str]) -> None:
    wire = TopicWire()
    pub = await publisher(topic, wire)
    assert pub.channel_count == 2
    for invalid in (-1, True, 2):
        with pytest.raises(ValueError):
            await pub.publish("a", channel=invalid)
    with pytest.raises(ValueError):
        await pub.publish_many([])
    assert wire.sent.empty()
    first = asyncio.create_task(pub.publish_many(["one", "two"]))
    key, body = await wire.request("Publish", 7)
    message = unpack(body, pb.PublishRequest())
    assert message.channel == 1
    assert len(message.values) == 2
    closing = asyncio.create_task(pub.close())
    await asyncio.sleep(0)
    assert wire.sent.empty()
    assert not closing.done()
    error = pb.PublishedValueStatus(error=ErrorMessage(message="rejected"))
    wire.answer(key, 7, pb.PublishResult(channel=1, status=pb.TopicFull, acceptedCount=2, valueStatus=[item(2), error]))
    result = await first
    assert not result.successful
    assert result.topic_full
    assert result.statuses[1].error == "rejected"
    destroy, body = await wire.request("DestroyPublisher")
    assert unpack(body, Int32Value()).value == 7
    wire.answer(destroy, 0, Empty())
    await closing
    assert pub.closed
    assert topic.active
    assert wire.cancelled
    with pytest.raises(RuntimeError):
        await pub.publish("late")


@pytest.mark.asyncio
async def test_cancelled_publish_and_real_error(topic: NamedTopic[str]) -> None:
    wire = TopicWire()
    pub = await publisher(topic, wire)
    pending = asyncio.create_task(pub.publish("uncertain"))
    key, _ = await wire.request("Publish", 7)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    wire.answer(key, 7, pb.PublishResult(channel=1, acceptedCount=1, valueStatus=[item(4)]))
    failed = asyncio.create_task(pub.publish("new", channel=0))
    current, body = await wire.request("Publish", 7)
    assert unpack(body, pb.PublishRequest()).channel == 0
    wire.respond(current, error=ErrorMessage(message="failure"))
    with pytest.raises(RemoteError, match="failure"):
        await failed
    assert wire.sent.empty()
    await topic.release()
    assert pub.closed
    assert not topic.active


@pytest.mark.asyncio
async def test_release_waits_within_deadline(topic: NamedTopic[str]) -> None:
    wire = TopicWire()
    pub = await publisher(topic, wire)
    async with topic._owner.lock:
        async with request_timeout(0.02):
            with pytest.raises(TimeoutError):
                await topic.release()
        assert topic._owner.lock.locked()
    assert topic.active
    assert not pub.closed
    pending = asyncio.create_task(pub.publish("still active"))
    key, _ = await wire.request("Publish", 7)
    wire.answer(key, 7, pb.PublishResult(channel=1, acceptedCount=1, valueStatus=[item(0)]))
    assert (await pending).successful
    await topic.release()
    assert pub.closed
    assert topic.released
    assert not topic._owner.lock.locked()


@pytest.mark.asyncio
async def test_release_during_child_ensure(topic: NamedTopic[str]) -> None:
    wire = TopicWire()
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        opening = asyncio.create_task(topic.create_publisher())
        await wire.ensure(topic._session.format)
        await wire.request("EnsurePublisher")
        await topic.release()
        with pytest.raises(ConnectionError):
            await opening
        assert wire.cancelled


@pytest.mark.asyncio
async def test_topic_destroy_event_does_not_complete_request(topic: NamedTopic[str]) -> None:
    wire = topic._stream._rpc
    publisher_wire = TopicWire()
    pub = await publisher(topic, publisher_wire)
    destroying = asyncio.create_task(topic.destroy())
    key, _ = await wire.request("DestroyTopic")
    event = pb.NamedTopicEvent(type=pb.TopicDestroyed)
    wire.respond(0, message=pack(pb.TopicServiceResponse(proxyId=3, type=pb.Event, message=pack(event))))
    await asyncio.sleep(0)
    assert pub.closed
    assert topic.destroyed
    assert not destroying.done()
    wire.respond(key, error=ErrorMessage(message="late failure"))
    with pytest.raises(RemoteError, match="late failure"):
        await destroying
    assert topic.destroyed


async def subscriber(topic: NamedTopic[str], wire: TopicWire, *, empty: bool = False) -> Subscriber[str]:
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        task = asyncio.create_task(topic.create_subscriber("workers", complete_on_empty=empty))
        await wire.ensure(topic._session.format)
        key, body = await wire.request("EnsureSimpleSubscriber")
        request = unpack(body, pb.EnsureSimpleSubscriberRequest())
        assert request.subscriberGroup == "workers"
        assert request.completeOnEmpty == empty
        wire.answer(key, 8, pb.EnsureSubscriberResponse(proxyId=8))
        return await task


def delivery(topic: NamedTopic[str], channel: int) -> pb.TopicElement:
    return pb.TopicElement(
        channel=channel,
        position=item(channel + 1).position,
        timestamp=datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc),
        value=topic._session._serializer.serialize("channel" + str(channel)),
    )


@pytest.mark.asyncio
async def test_explicit_commit_each_channel(topic: NamedTopic[str]) -> None:
    wire = TopicWire()
    sub = await subscriber(topic, wire, empty=True)
    assert sub.group == "workers"
    for bad in (0, False, -1, 2**31):
        with pytest.raises(ValueError):
            await sub.receive_many(bad)
    read = asyncio.create_task(sub.receive_many(2))
    key, body = await wire.request("SimpleReceive", 8)
    assert unpack(body, pb.SimpleReceiveRequest()).maxMessages == 2
    wire.answer(key, 8, pb.SimpleReceiveResponse(values=[delivery(topic, 0), delivery(topic, 1)]))
    rows = await read
    assert [row.value for row in rows] == ["channel0", "channel1"]
    assert wire.sent.empty()
    other = await subscriber(topic, TopicWire())
    with pytest.raises(ValueError):
        await other.commit(rows[0])
    with pytest.raises(ValueError):
        await sub.commit(replace(rows[0], position=rows[1].position))
    for i, row in enumerate(rows):
        assert row.position == TopicPosition(2**53 + 1, i + 1)
        assert row.timestamp == datetime(2026, 2, 3, 4, 5, 6, tzinfo=timezone.utc)
        task = asyncio.create_task(sub.commit(row))
        key, body = await wire.request("CommitPosition", 8)
        pair = unpack(body, pb.ChannelAndPosition())
        assert pair.channel == i
        assert pair.position == item(i + 1).position
        wire.answer(
            key, 8, pb.CommitResponse(channel=i, position=pair.position, head=item(4).position, status=pb.Committed)
        )
        result = await task
        assert result.successful
        assert result.status == CommitStatus.COMMITTED
        assert result.head == TopicPosition(2**53 + 1, 4)
    await topic.release()
    assert sub.closed
    assert other.closed


@pytest.mark.asyncio
async def test_commit_rejection_and_terminal_errors(topic: NamedTopic[str]) -> None:
    wire = TopicWire()
    sub = await subscriber(topic, wire)
    read = asyncio.create_task(sub.receive())
    key, _ = await wire.request("SimpleReceive", 8)
    wire.answer(key, 8, pb.SimpleReceiveResponse(values=[delivery(topic, 1)]))
    row = await read
    assert row is not None
    for status in (pb.Rejected, pb.Unowned, pb.NothingToCommit):
        commit = asyncio.create_task(sub.commit(row))
        key, _ = await wire.request("CommitPosition", 8)
        wire.answer(key, 8, pb.CommitResponse(channel=1, status=status, error=ErrorMessage(message="stale")))
        result = await commit
        assert not result.successful
        assert result.status.value == status
        assert result.error == "stale"
    for status in (pb.Committed, pb.AlreadyCommitted):
        commit = asyncio.create_task(sub.commit(row))
        key, _ = await wire.request("CommitPosition", 8)
        wire.answer(key, 8, pb.CommitResponse(status=status, channel=0, position=item(2).position))
        with pytest.raises(ValueError, match="Mismatched"):
            await commit
    commit = asyncio.create_task(sub.commit(row))
    key, _ = await wire.request("CommitPosition", 8)
    message = pb.CommitResponse(status=pb.Committed, channel=1, position=item(2).position)
    wire.respond(key, message=pack(pb.TopicServiceResponse(proxyId=8, message=pack(message))))
    wire.respond(key, error=ErrorMessage(message="late"))
    with pytest.raises(RemoteError, match="late"):
        await commit
    await topic.release()
    with pytest.raises(RuntimeError):
        await sub.commit(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["cancel", "close", "release", "session", "destroyed"])
async def test_stop_blocked_subscriber(topic: NamedTopic[str], reason: str) -> None:
    wire = TopicWire()
    sub = await subscriber(topic, wire)
    pending = asyncio.create_task(sub.receive())
    key, _ = await wire.request("SimpleReceive", 8)
    wire.answer(key, 8, pb.SimpleReceiveResponse(status=pb.ChannelExhausted))
    key, _ = await wire.request("SimpleReceive", 8)
    assert not pending.done()
    if reason == "cancel":
        pending.cancel()
    elif reason == "close":
        await sub.close()
    elif reason == "release":
        await topic.release()
    elif reason == "session":
        await topic._session.close()
    else:
        event = pb.SubscriberEvent(type=pb.SubscriberGroupDestroyed)
        wire.respond(0, message=pack(pb.TopicServiceResponse(proxyId=8, type=pb.Event, message=pack(event))))
    with pytest.raises(asyncio.CancelledError if reason == "cancel" else ConnectionError):
        await pending
    assert sub.closed
    assert wire.cancelled
    assert wire.sent.empty()
    assert topic.active == (reason not in ("session", "release"))
    await sub.close()
    with pytest.raises(RuntimeError):
        await sub.receive()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["overflow", "invalid", "empty", "unknown"])
async def test_malformed_receive_retires_only_subscriber(topic: NamedTopic[str], bad: str) -> None:
    wire = TopicWire()
    sub = await subscriber(topic, wire, empty=True)
    pending = asyncio.create_task(sub.receive())
    key, _ = await wire.request("SimpleReceive", 8)
    row = delivery(topic, 1)
    if bad == "invalid":
        row.ClearField("timestamp")
    values = [row, row] if bad == "overflow" else [row]
    status = {"unknown": pb.UnknownSubscriber, "empty": pb.ChannelExhausted}.get(bad, pb.ReceiveSuccess)
    wire.answer(key, 8, pb.SimpleReceiveResponse(status=status, values=values))
    with pytest.raises((ValueError, RuntimeError)):
        await pending
    assert sub.closed
    assert topic.active
    assert wire.sent.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["pof"], indirect=True)
@pytest.mark.parametrize("bad", [b"", bytes.fromhex("154280"), bytes.fromhex("15939c010040"), bytes.fromhex("1564")])
async def test_pof_topic_failures_isolate_subscriber(topic: NamedTopic[Any], bad: bytes) -> None:
    pw, sw = TopicWire(), TopicWire()
    pub = await publisher(topic, pw)
    sub = await subscriber(topic, sw)
    for invalid in [None, object(), 1, NewAccount("EUR", 42, "Ada")]:
        with pytest.raises(ValueError):
            await pub.publish_many(["valid", invalid])
    assert pw.sent.empty()
    read = asyncio.create_task(sub.receive())
    key, _ = await sw.request("SimpleReceive", 8)
    element = delivery(topic, 0)
    element.value = bad
    sw.answer(key, 8, pb.SimpleReceiveResponse(values=[element]))
    with pytest.raises(ValueError):
        await read
    assert sub.closed
    assert sw.sent.empty()
    assert not pub.closed
    declined = asyncio.create_task(pub.publish("valid"))
    key, _ = await pw.request("Publish", 7)
    pw.respond(key, error=ErrorMessage(message="conversion error"))
    with pytest.raises(RemoteError, match="conversion error"):
        await declined
    successor = TopicWire()
    fresh = await subscriber(topic, successor)
    read = asyncio.create_task(fresh.receive())
    key, _ = await successor.request("SimpleReceive", 8)
    v2 = PofSerializer(new_context())
    element.value = v2.serialize(NewAccount("EUR", 42, "Ada"))
    successor.answer(key, 8, pb.SimpleReceiveResponse(values=[element]))
    row = await read
    assert row is not None
    assert row.value == Account("Ada", 42)
    edited = row.value.with_changes(balance=43)
    pending = asyncio.create_task(pub.publish_many([pof.Int32(1), pof.Int64(1), edited]))
    key, body = await pw.request("Publish", 7)
    values = unpack(body, pb.PublishRequest()).values
    assert list(values) == [
        bytes.fromhex("154101"),
        bytes.fromhex("154201"),
        v2.serialize(NewAccount("EUR", 43, "Ada")),
    ]
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await topic.release()
    assert pub.closed
    assert fresh.closed
    assert pw.sent.empty()
