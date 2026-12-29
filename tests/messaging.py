# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Test-only v1 messaging probe against a native Java peer on the server classpath."""

import asyncio
import base64
import importlib.util
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import grpc
from google.protobuf import descriptor_pool, message_factory
from google.protobuf.any_pb2 import Any as Envelope
from google.protobuf.empty_pb2 import Empty
from google.protobuf.timestamp_pb2 import Timestamp
from google.protobuf.wrappers_pb2 import BytesValue, Int32Value, StringValue

from coherence import Options, Session
from coherence.common_messages_v1_pb2 import OptionalValue
from coherence.proxy_service_messages_v1_pb2 import ProxyRequest
from coherence.proxy_service_v1_pb2_grpc import ProxyServiceStub
from coherence.util import RequestFactoryV1


def schema(member: Any, service: str) -> Any:
    # Use this release's service messages, including its exact enum values.
    # The generated proxy, common and well-known types above supply the imports.
    encoded = member.request(f"schema {service}", "OK")
    if encoded == "absent":
        return None
    return descriptor_pool.Default().AddSerializedFile(base64.b64decode(encoded, validate=True))


def pack(value: Any) -> Envelope:
    envelope = Envelope()
    envelope.Pack(value)
    return envelope


def unpack(envelope: Envelope, target: Any) -> Any:
    if not envelope.Unpack(target):
        raise AssertionError((envelope.type_url, target.DESCRIPTOR.full_name))
    return target


def status(result: Any) -> str:
    enum = result.DESCRIPTOR.fields_by_name["status"].enum_type
    return str(enum.values_by_number[result.status].name)


async def witness(java: Any, op: str, name: str) -> str:
    return await asyncio.to_thread(java.request, f"{op} {name}", "OK")


class RemoteError(Exception):
    """An Error for the current request, distinct from an RPC transport error."""


class Service:
    """One service per subChannel. Single flight keeps every correlation check explicit."""

    def __init__(self, session: Session, descriptor: Any, protocol: str):
        self.stream = ProxyServiceStub(session.channel).subChannel(timeout=90)
        self.descriptor = descriptor
        self.protocol = protocol
        self.codec = session._serializer
        self.prefix = "NamedQueue" if protocol == "QueueService" else "TopicService"
        self.init = RequestFactoryV1.init_sub_channel(session.scope, session.format, protocol)
        self.request_id = self.init.id

    def close(self) -> None:
        self.stream.cancel()

    def message(self, name: str, **kwargs: Any) -> Any:
        return message_factory.GetMessageClass(self.descriptor.message_types_by_name[name])(**kwargs)

    async def open(self) -> None:
        await self.stream.write(self.init)
        reply = await self.stream.read()
        assert reply is not grpc.aio.EOF, self.protocol
        assert reply.id == self.init.id
        assert reply.HasField("init") and reply.init.protocolVersion == 1, reply
        print("negotiated", self.protocol, self.codec.format, reply.init.version, reply.init.protocolVersion)

    async def call(self, op: str, target: int = 0, body: Any = None) -> Any:
        self.request_id += 1
        request = self.message(self.prefix + "Request", type=op)
        if target:
            if self.prefix == "NamedQueue":
                request.queueId = target
            else:
                request.proxyId = target
        if body is not None:
            request.message.CopyFrom(pack(body))
        await self.stream.write(ProxyRequest(id=self.request_id, message=pack(request)))
        result = None
        while True:
            reply = await self.stream.read()
            assert reply is not grpc.aio.EOF, op
            if reply.id == 0:
                # Unsolicited lifecycle events can precede or follow Complete.
                event = unpack(reply.message, self.message(self.prefix + "Response"))
                assert event.type != 0, event
                continue
            assert reply.id == self.request_id, (op, reply)
            if reply.HasField("error"):
                raise RemoteError(reply.error.message)
            if reply.HasField("complete"):
                return result
            assert reply.HasField("message") and result is None, (op, reply)
            result = unpack(reply.message, self.message(self.prefix + "Response"))
            assert result.type == 0
            if target:
                actual = result.queueId if self.prefix == "NamedQueue" else result.proxyId
                assert actual == target, (op, actual, target)


async def ensure_queue(service: Service, name: str, kind: str) -> int:
    ensure = service.message("EnsureQueueRequest", queue=name, type=kind)
    result = await service.call("EnsureQueue", body=ensure)
    assert result.queueId
    return int(result.queueId)


async def offer(service: Service, queue: int, op: str, value: str) -> None:
    response = await service.call(op, queue, BytesValue(value=service.codec.serialize(value)))
    assert unpack(response.message, service.message("QueueOfferResult")).succeeded


async def read(service: Service, queue: int, op: str, expected: str | None) -> None:
    response = await service.call(op, queue)
    value = unpack(response.message, OptionalValue())
    assert value.present == (expected is not None)
    if value.present:
        assert service.codec.deserialize(value.value) == expected


async def exchange(service: Service, java: Any, kind: str) -> None:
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
    print("verified messaging", kind, service.codec.format)


async def queues(session: Session, descriptor: Any, java: Any) -> None:
    # Closing a service stream after an acknowledged offer must not destroy
    # the queue. Reacquire by name and never replay the original mutation.
    name = "retained-" + uuid4().hex
    with closing(Service(session, descriptor, "QueueService")) as original:
        await original.open()
        queue = await ensure_queue(original, name, "Queue")
        await offer(original, queue, "OfferTail", "once")

    with closing(Service(session, descriptor, "QueueService")) as service:
        await service.open()
        queue = await ensure_queue(service, name, "Queue")
        await read(service, queue, "PollHead", "once")
        await read(service, queue, "PollHead", None)
        assert await service.call("Destroy", queue) is None

        for kind in ("Queue", "Deque", "PagedQueue"):
            await exchange(service, java, kind)


def position(service: Service, topic_position: Any) -> str:
    paged = unpack(topic_position.position, service.message("PagedPosition"))
    return f"{paged.page}/{paged.offset}"


async def ensure_topic(service: Service, name: str) -> None:
    result = await service.call("EnsureTopic", body=service.message("EnsureTopicRequest", topic=name))
    assert result.proxyId


async def destroy(service: Service, op: str, value: Int32Value | StringValue) -> None:
    response = await service.call(op, body=value)
    unpack(response.message, Empty())


async def publish(service: Service, java: Any) -> None:
    name = "pub-" + uuid4().hex
    await ensure_topic(service, name)
    assert await witness(java, "group", name) == "ready"
    result = await service.call("EnsurePublisher", body=service.message("EnsurePublisherRequest", topic=name))
    pub = unpack(result.message, service.message("EnsurePublisherResponse"))
    assert pub.proxyId and pub.channelCount > 0
    values = [service.codec.serialize(v) for v in ("first", "second")]
    result = await service.call("Publish", pub.proxyId, service.message("PublishRequest", channel=0, values=values))
    sent = unpack(result.message, service.message("PublishResult"))
    assert sent.channel == 0 and status(sent) == "Success"
    assert sent.acceptedCount == len(sent.valueStatus) == 2
    assert all(row.HasField("position") for row in sent.valueStatus), sent
    positions = [position(service, row.position) for row in sent.valueStatus]
    assert len(set(positions)) == 2
    assert (await witness(java, "consume", name)).split() == positions
    await destroy(service, "DestroyPublisher", Int32Value(value=pub.proxyId))
    await destroy(service, "DestroyTopic", StringValue(value=name))
    print("verified messaging publisher", service.codec.format)


async def subscribe(service: Service, java: Any) -> None:
    name = "sub-" + uuid4().hex
    await ensure_topic(service, name)
    request = service.message(
        "EnsureSimpleSubscriberRequest", topic=name, subscriberGroup="python", completeOnEmpty=True
    )
    result = await service.call("EnsureSimpleSubscriber", body=request)
    sub = unpack(result.message, service.message("EnsureSubscriberResponse"))
    assert sub.proxyId
    positions = (await witness(java, "publish", name)).split()
    assert len(positions) == 2
    for expected, where in zip(("one", "two"), positions):
        result = await service.call(
            "SimpleReceive", sub.proxyId, service.message("SimpleReceiveRequest", maxMessages=1)
        )
        received = unpack(result.message, service.message("SimpleReceiveResponse"))
        assert status(received) == "ReceiveSuccess" and len(received.values) == 1, received
        row = received.values[0]
        assert isinstance(row.timestamp, Timestamp) and row.timestamp.seconds > 0
        assert row.channel == 0 and service.codec.deserialize(row.value) == expected
        assert position(service, row.position) == where
        body = service.message("ChannelAndPosition", channel=row.channel, position=row.position)
        result = await service.call("CommitPosition", sub.proxyId, body)
        commit = unpack(result.message, service.message("CommitResponse"))
        assert status(commit) == "Committed" and not commit.HasField("error"), commit
        assert commit.channel == row.channel and commit.position == row.position
    result = await service.call("SimpleReceive", sub.proxyId, service.message("SimpleReceiveRequest", maxMessages=1))
    received = unpack(result.message, service.message("SimpleReceiveResponse"))
    assert status(received) == "ReceiveSuccess" and not received.values
    assert await witness(java, "remaining", name) == "0"
    await destroy(service, "DestroySubscriber", Int32Value(value=sub.proxyId))
    await destroy(service, "DestroyTopic", StringValue(value=name))
    print("verified messaging subscriber", service.codec.format)


async def topics(session: Session, descriptor: Any, java: Any) -> None:
    with closing(Service(session, descriptor, "TopicService")) as service:
        if descriptor is None:
            try:
                await service.open()
            except grpc.aio.AioRpcError as exc:
                assert exc.code() == grpc.StatusCode.FAILED_PRECONDITION
                assert "TopicService" in str(exc.details())
                print("verified messaging unavailable", session.format)
                return
            raise AssertionError("Unexpected TopicService acceptance")
        await service.open()
        await publish(service, java)
        await subscribe(service, java)


async def probe(member: Any, port: str, expect_topics: bool) -> None:
    queue = schema(member, "queue")
    topic = schema(member, "topic")
    assert queue is not None and (topic is not None) == expect_topics
    for wire in ("json", "pof"):
        options = Options(address="127.0.0.1:" + port, ser_format=wire)
        assert options.address == "127.0.0.1:" + port
        session = await Session.create(options)
        try:
            assert session.format == wire and session._protocol_version == 1
            cache = await session.get_cache("control-" + uuid4().hex)
            await cache.put("k", "ready")
            await queues(session, queue, member)
            await topics(session, topic, member)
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
        cp = s2.compile_fixture(deps, temp, [Path("tests/fixtures/messaging/MessagingPeer.java")])
        with s2.cluster(cp, "grpc.client.interop.MessagingPeer") as (member, _, port):
            asyncio.run(probe(member, port, not core.startswith("coherence-14.1.2")))


if __name__ == "__main__":
    run(Path(sys.argv[1]), Path(sys.argv[2]))
