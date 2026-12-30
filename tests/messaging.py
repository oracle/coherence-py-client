# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""V1 messaging checks against a native Java peer on the server classpath."""

import asyncio
import importlib.util
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.timestamp_pb2 import Timestamp
from google.protobuf.wrappers_pb2 import BytesValue, Int32Value, StringValue

from coherence import Options, Session
from coherence import queue_service_messages_v1_pb2 as queue_pb
from coherence import topic_service_messages_v1_pb2 as topic_pb
from coherence._messaging import RemoteError, Stream, unpack
from coherence.common_messages_v1_pb2 import OptionalValue
from tests.messaging_api import (
    check_anonymous,
    check_assignment,
    check_deque,
    check_publishers,
    check_queue_controls,
    check_queues,
    check_recovery,
    check_subscribers,
    check_topic_controls,
    witness,
)
from tests.messaging_portable import check_portable


def status(result: Any) -> str:
    enum = result.DESCRIPTOR.fields_by_name["status"].enum_type
    return str(enum.values_by_number[result.status].name)


async def ensure_queue(service: Stream, name: str, kind: str) -> int:
    ensure = queue_pb.EnsureQueueRequest(queue=name, type=kind)
    result = await service.call("EnsureQueue", body=ensure)
    assert result.queueId
    return int(result.queueId)


async def offer(service: Stream, queue: int, op: str, value: str) -> None:
    response = await service.call(op, queue, BytesValue(value=service.session._serializer.serialize(value)))
    assert unpack(response.message, queue_pb.QueueOfferResult()).succeeded


async def read(service: Stream, queue: int, op: str, expected: str | None) -> None:
    response = await service.call(op, queue)
    value = unpack(response.message, OptionalValue())
    assert value.present == (expected is not None)
    if value.present:
        assert service.session._serializer.deserialize(value.value) == expected


async def exchange(service: Stream, java: Any, kind: str) -> None:
    name = "queue-" + uuid4().hex
    queue = await ensure_queue(service, name, kind)
    if kind == "Queue":
        try:
            await ensure_queue(service, name, "Deque")
        except RemoteError as error:
            assert str(error)
        else:
            raise AssertionError("Conflicting queue kind accepted")
    await read(service, queue, "PeekHead", None)
    if kind == "Deque":
        await offer(service, queue, "OfferTail", "right")
        await offer(service, queue, "OfferHead", "left")
        await read(service, queue, "PeekTail", "right")
        assert await witness(java, kind, name) == "deque"
        await read(service, queue, "PollTail", "back")
        await read(service, queue, "PollHead", "front")
    else:
        await offer(service, queue, "OfferTail", "first")
        await offer(service, queue, "OfferTail", "second")
        await read(service, queue, "PeekHead", "first")
        assert await witness(java, kind, name) == "fifo"
        await read(service, queue, "PollHead", "one")
        await read(service, queue, "PollHead", "two")
    await read(service, queue, "PollHead", None)
    assert await service.call("Destroy", queue) is None
    print("verified messaging", kind, service.session._serializer.format)


async def queues(session: Session, java: Any) -> None:
    # Closing a service stream after an acknowledged offer must not destroy
    # the queue. Reacquire by name and never replay the original mutation.
    name = "retained-" + uuid4().hex
    with closing(await session._messaging.open("QueueService")) as original:
        queue = await ensure_queue(original, name, "Queue")
        await offer(original, queue, "OfferTail", "once")

    with closing(await session._messaging.open("QueueService")) as service:
        queue = await ensure_queue(service, name, "Queue")
        await read(service, queue, "PollHead", "once")
        await read(service, queue, "PollHead", None)
        assert await service.call("Destroy", queue) is None

        for kind in ("Queue", "Deque", "PagedQueue"):
            await exchange(service, java, kind)


def position(service: Stream, topic_position: Any) -> str:
    paged = unpack(topic_position.position, topic_pb.PagedPosition())
    return f"{paged.page}/{paged.offset}"


async def ensure_topic(service: Stream, name: str) -> None:
    result = await service.call("EnsureTopic", body=topic_pb.EnsureTopicRequest(topic=name))
    assert result.proxyId


async def destroy(service: Stream, op: str, value: Int32Value | StringValue) -> None:
    response = await service.call(op, body=value)
    unpack(response.message, Empty())


async def publish(service: Stream, java: Any) -> None:
    name = "pub-" + uuid4().hex
    await ensure_topic(service, name)
    assert await witness(java, "group", name) == "ready"
    result = await service.call("EnsurePublisher", body=topic_pb.EnsurePublisherRequest(topic=name))
    pub = unpack(result.message, topic_pb.EnsurePublisherResponse())
    assert pub.proxyId and pub.channelCount > 0
    values = [service.session._serializer.serialize(v) for v in ("first", "second")]
    result = await service.call("Publish", pub.proxyId, topic_pb.PublishRequest(channel=0, values=values))
    sent = unpack(result.message, topic_pb.PublishResult())
    assert sent.channel == 0 and status(sent) == "Success"
    assert sent.acceptedCount == len(sent.valueStatus) == 2
    assert all(row.HasField("position") for row in sent.valueStatus), sent
    positions = [position(service, row.position) for row in sent.valueStatus]
    assert len(set(positions)) == 2
    assert (await witness(java, "consume", name)).split() == positions
    await destroy(service, "DestroyPublisher", Int32Value(value=pub.proxyId))
    await destroy(service, "DestroyTopic", StringValue(value=name))
    print("verified messaging publisher", service.session._serializer.format)


async def subscribe(service: Stream, java: Any) -> None:
    name = "sub-" + uuid4().hex
    await ensure_topic(service, name)
    request = topic_pb.EnsureSimpleSubscriberRequest(topic=name, subscriberGroup="python", completeOnEmpty=True)
    result = await service.call("EnsureSimpleSubscriber", body=request)
    sub = unpack(result.message, topic_pb.EnsureSubscriberResponse())
    assert sub.proxyId
    positions = (await witness(java, "publish", name)).split()
    assert len(positions) == 2
    for expected, where in zip(("one", "two"), positions):
        result = await service.call("SimpleReceive", sub.proxyId, topic_pb.SimpleReceiveRequest(maxMessages=1))
        received = unpack(result.message, topic_pb.SimpleReceiveResponse())
        assert status(received) == "ReceiveSuccess" and len(received.values) == 1, received
        row = received.values[0]
        assert isinstance(row.timestamp, Timestamp) and row.timestamp.seconds > 0
        assert row.channel == 0 and service.session._serializer.deserialize(row.value) == expected
        assert position(service, row.position) == where
        body = topic_pb.ChannelAndPosition(channel=row.channel, position=row.position)
        result = await service.call("CommitPosition", sub.proxyId, body)
        commit = unpack(result.message, topic_pb.CommitResponse())
        assert status(commit) == "Committed" and not commit.HasField("error"), commit
        assert commit.channel == row.channel and commit.position == row.position
    result = await service.call("SimpleReceive", sub.proxyId, topic_pb.SimpleReceiveRequest(maxMessages=1))
    received = unpack(result.message, topic_pb.SimpleReceiveResponse())
    assert status(received) == "ReceiveSuccess" and not received.values
    assert await witness(java, "remaining", name) == "0"
    await destroy(service, "DestroySubscriber", Int32Value(value=sub.proxyId))
    await destroy(service, "DestroyTopic", StringValue(value=name))
    print("verified messaging subscriber", service.session._serializer.format)


async def topics(session: Session, expect_topics: bool, java: Any) -> None:
    if not expect_topics:
        try:
            await session._messaging.open("TopicService")
        except grpc.aio.AioRpcError as exc:
            assert exc.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert "TopicService" in str(exc.details())
            print("verified messaging unavailable", session.format)
            return
        raise AssertionError("Unexpected TopicService acceptance")
    with closing(await session._messaging.open("TopicService")) as service:
        await publish(service, java)
        await subscribe(service, java)


async def probe(member: Any, port: str, expect_topics: bool, expect_expiry: bool) -> None:
    for wire in ("json", "pof"):
        options = Options(address="127.0.0.1:" + port, ser_format=wire)
        assert options.address == "127.0.0.1:" + port
        session = await Session.create(options)
        try:
            assert session.format == wire and session._protocol_version == 1
            cache = await session.get_cache("control-" + uuid4().hex)
            await cache.put("k", "ready")
            await queues(session, member)
            await topics(session, expect_topics, member)
            await check_queue_controls(session, expiry=expect_expiry)
            await check_queues(session, member)
            await check_deque(session, member)
            if expect_topics:
                await check_publishers(session, member)
                await check_subscribers(session, member)
                await check_topic_controls(session, member)
                await check_recovery(session, member)
                await check_assignment(session, member)
                await check_anonymous(session, member)
            else:
                try:
                    await session.get_topic("unavailable")
                except grpc.aio.AioRpcError as error:
                    assert error.code() == grpc.StatusCode.FAILED_PRECONDITION
                    print("verified public unavailable", session.format)
                else:
                    raise AssertionError("Unexpected topic handle")
            assert await cache.get("k") == "ready"
            await cache.destroy()
            print("verified messaging reuse", wire)
        finally:
            await session.close()


def run(fixtures: Path, classpath: Path) -> None:
    if not __debug__:
        raise RuntimeError("The messaging checks require Python assertions")
    spec = importlib.util.spec_from_file_location("s2", fixtures / "live/run.py")
    assert spec and spec.loader
    s2: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s2)
    deps = classpath.read_text().strip()
    (core,) = [
        Path(f).name
        for f in deps.split(os.pathsep)
        if Path(f).name.startswith("coherence-") and Path(f).name.removeprefix("coherence-")[:1].isdigit()
    ]
    print("messaging server", core)
    with tempfile.TemporaryDirectory() as temp:
        peers = [
            Path("tests/fixtures/messaging") / f"{name}.java" for name in ("MessagingPeer", "PortableMessagingPeer")
        ]
        cp = s2.compile_fixture(deps, temp, peers)
        expect_topics = not core.startswith("coherence-14.1.2")
        with s2.cluster(cp, "grpc.client.interop.MessagingPeer") as (member, _, port):
            asyncio.run(probe(member, port, expect_topics, not core.startswith("coherence-14.1.2-0-10")))
        with s2.cluster(cp, "grpc.client.interop.PortableMessagingPeer") as (member, _, port):
            asyncio.run(check_portable(member, port, expect_topics))


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]))
