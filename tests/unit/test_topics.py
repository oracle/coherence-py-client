# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from google.protobuf.empty_pb2 import Empty
from google.protobuf.wrappers_pb2 import Int32Value

from coherence import NamedTopic, Options, Publisher, Session, TopicPosition, request_timeout
from coherence import topic_service_messages_v1_pb2 as pb
from coherence._messaging import RemoteError, pack, unpack
from coherence.common_messages_v1_pb2 import Complete, ErrorMessage
from coherence.topic import _acknowledge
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

    async def ensure(self) -> None:
        await self.init("TopicService", fmt="json")
        key, body = await self.request("EnsureTopic")
        assert unpack(body, pb.EnsureTopicRequest()).topic == "news"
        self.answer(key, 3)


@pytest_asyncio.fixture
async def topic() -> AsyncIterator[NamedTopic[str]]:
    wire = TopicWire()
    with (
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
        patch("coherence._messaging.ProxyServiceStub") as stub,
    ):
        stub.return_value.subChannel.return_value = wire
        session = Session(Options(scope="tenant", request_timeout_seconds=2))
        session._handshake._protocol_version = 1
        try:
            task = asyncio.create_task(session.get_topic("news"))
            await wire.ensure()
            result = await task
            assert result is await session.get_topic("news")
            yield result
        finally:
            await session.close()


async def publisher(topic: NamedTopic[str], wire: TopicWire) -> Publisher[str]:
    with patch("coherence._messaging.ProxyServiceStub") as stub:
        stub.return_value.subChannel.return_value = wire
        task = asyncio.create_task(topic.create_publisher(channel=1))
        await wire.ensure()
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
        await wire.ensure()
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
