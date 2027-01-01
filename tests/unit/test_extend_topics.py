# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""NamedTopic 1 controls and independent session lifetimes."""

import asyncio
from collections import deque
from dataclasses import replace
from typing import Any, Callable

import pytest

from coherence import CommitStatus, OperationNotSupportedError, Session, TopicPosition, WriteOutcomeUnknown
from coherence import _extend_topic_wire as topic
from coherence import _pof as pof
from coherence._extend_wire import ProtocolError, Response
from tests.unit.test_extend import CONNECTED, Peer, extend_options

# CE 26.10 message bodies from coherence-go-client #470 topic_test.go.
PUBLISHED = bytes.fromhex(
    "9e0800004101016b025902009c080000410101840900004295034040019c08000041010184090000429503016a404040"
    "0441baff7f05429503069d0800004e0753756363657373404040"
)
RECEIVED = bytes.fromhex(
    "a2080000564c021112410315412a0a019503009fe4dea6da681112410315412b0a019503019fe4dea6da68"
    "02a10800004e075375636365737340038409000042400141bfffffff0f404040"
)
COMMIT = bytes.fromhex(
    "570286090100410001840900004295034002870900004e09436f6d6d69747465644003644084090000429503016a4040"
)
POS = TopicPosition(213, 0)
URI = "channel:7#NamedTopicProtocol"
ASSIGNED = bytes.fromhex("0719010a41010c5641010140")  # channel 1
DISCONNECTED = bytes.fromhex("0719010a410840")
OWNED = pof.encode_raw([pof.Int32(1)]) + b"\x40"
ACK = COMMIT.replace(b"\x41\x00", b"\x41\x01", 1)


def reply(body: bytes, decode: Callable[[Response], Any]) -> Any:
    return Response(bytes.fromhex("07000100420503") + body).decode(7, 1, 0, 5, decode)


@pytest.mark.parametrize(
    ("body", "decode"),
    [
        (PUBLISHED, lambda r: topic.published(r, 1, 2)),
        (RECEIVED, lambda r: topic.received(r, 2)),
        (COMMIT, lambda r: topic.committed(r, 0, POS)),
    ],
)
def test_exact_body(body: bytes, decode: Callable[[Response], Any]) -> None:
    assert reply(body, decode)
    for i in range(len(body)):
        with pytest.raises(ValueError):
            reply(body[:i], decode)
    with pytest.raises(ProtocolError):
        reply(body + b"\x40", decode)


def test_partial_acknowledgement() -> None:
    full = PUBLISHED.replace(b"\x07Success", b"\x09TopicFull")
    status = reply(full, lambda r: topic.published(r, 1, 3))
    assert status.topic_full
    assert not status.successful
    assert status.accepted_count == 2
    assert [s.position for s in status.statuses] == [POS, TopicPosition(213, 1)]
    assert [x.value for x in reply(RECEIVED, lambda r: topic.received(r, 2))] == [b"\x15A*", b"\x15A+"]
    assert reply(COMMIT, lambda r: topic.committed(r, 0, POS)).status is CommitStatus.COMMITTED
    rejected = COMMIT.replace(
        b"\x09Committed\x40\x03\x64", b"\x08Rejected" + bytes.fromhex("40030000004e0141014e014202564e00036440")
    )
    result = reply(rejected, lambda r: topic.committed(r, 0, POS))
    assert result.status is CommitStatus.REJECTED
    assert not result.successful


@pytest.mark.parametrize(
    ("body", "decode"),
    [
        (PUBLISHED, lambda r: topic.published(r, 0, 2)),
        (PUBLISHED, lambda r: topic.published(r, 1, 3)),
        (PUBLISHED.replace(b"\x01\x9c\x08", b"\x00\x9c\x08"), lambda r: topic.published(r, 1, 2)),
        (RECEIVED, lambda r: topic.received(r, 1)),
        (RECEIVED.replace(b"\x12A", b"\x12@"), lambda r: topic.received(r, 2)),
        (RECEIVED.replace(b"\x95\x03\x01\x9f", b"\x95\x03\x00\x9f"), lambda r: topic.received(r, 2)),
        (COMMIT, lambda r: topic.committed(r, 1, POS)),
        (COMMIT, lambda r: topic.committed(r, 0, TopicPosition(213, 1))),
        (COMMIT.replace(b"Committed", b"Unknown!!"), lambda r: topic.committed(r, 0, POS)),
    ],
)
def test_malformed_result(body: bytes, decode: Callable[[Response], Any]) -> None:
    with pytest.raises(ValueError):
        reply(body, decode)


class Script(Peer):
    def __init__(self) -> None:
        super().__init__()
        self.replies: deque[tuple[bytes, ...]] = deque()
        self.feed(CONNECTED)
        self.reply(0, 4, 2, pof.Int32(2), kind=12)

    def ensure(self, value: object) -> None:
        self.reply(2, 1, 3, value)
        self.reply(0, 4, 4, pof.Int32(7), kind=14)

    def write(self, packet: bytes) -> None:
        super().write(packet)
        if len(self.sent) > 4 and self.replies:
            for frame in self.replies.popleft():
                self.feed(frame)


def response(seq: int, body: bytes, channel: int = 7) -> bytes:
    return bytes([channel, 0, 1, 0, 0x42, seq, 3]) + body


async def session_for(monkeypatch: pytest.MonkeyPatch, *scripts: Peer) -> Session:
    cache = Script()
    cache.ensure("channel:7#NamedCacheProtocol")
    peers = iter((cache, *scripts))
    monkeypatch.setattr(asyncio, "open_connection", lambda host, port: next(peers).connect(host, port))
    return await Session.create(extend_options())


@pytest.mark.asyncio
async def test_unavailable_topic_keeps_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    denied = Peer()
    denied.feed(CONNECTED)
    denied.feed(bytes.fromhex("000c04004202016140"))
    session = await session_for(monkeypatch, denied)
    try:
        before = session.capabilities
        with pytest.raises(OperationNotSupportedError):
            await session.get_topic("missing")
        assert denied.closed
        assert session.capabilities == before
        assert b"TopicServiceProtocol" in denied.sent[0]
        assert b"NamedTopicProtocol" in denied.sent[0]
        assert b"CacheServiceProtocol" not in denied.sent[0]
        assert b"NamedCacheProtocol" not in denied.sent[0]
        assert b"TopicServiceProxy" in denied.sent[1]
        assert (await session.get_cache("working")).active
    finally:
        await session.close()


async def subscriber(monkeypatch: pytest.MonkeyPatch) -> tuple[Session, Script, Any]:
    topic_peer = Script()
    topic_peer.ensure(URI)
    child = Script()
    uid = pof.UserType(14, 0, ((0, pof.Int64(1)),))
    member = pof.UserType(599, 0, ((0, pof.Int32(3)), (1, pof.Int32(1)), (2, uid), (3, pof.Int64((1 << 32) + 3))))
    group = pof.UserType(560, 0, ((0, "group"),))
    child.ensure(pof.ObjectArray((URI, member, group)))
    session = await session_for(monkeypatch, topic_peer, child)
    news: Any = await session.get_topic("news")
    sub = await news.create_subscriber("group")
    child.wrote.clear()
    return session, child, sub


@pytest.mark.asyncio
@pytest.mark.parametrize("ordinal", [1, 2, 8])
async def test_assignment_generation(monkeypatch: pytest.MonkeyPatch, ordinal: int) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        peer.replies.append((response(5, RECEIVED),))
        first, second = await sub.receive_many(2)
        for altered in (replace(first, channel=0), replace(first, position=second.position)):
            with pytest.raises(ValueError):
                await sub.commit(altered)
        # A disconnect can precede an immediate reallocation, even in one read.
        loss = bytes([7, 25, 1, 10, 0x41, ordinal, 0x40])
        peer.replies.append((response(6, OWNED), loss, ASSIGNED))
        with pytest.raises(ValueError):
            await sub.commit(first)
        assert len(peer.sent) == 6
        assert not sub.closed
        peer.replies.append((response(7, RECEIVED),))
        again, _ = await sub.receive_many(2)
        assert first == again
        with pytest.raises(ValueError):
            await sub.commit(first)
        peer.replies.extend([(response(8, OWNED),), (response(9, ACK),)])
        assert (await sub.commit(again)).successful
        with pytest.raises(ValueError):
            await sub.commit(again)
        assert not peer.replies
    finally:
        await session.close()
    assert sub.closed
    assert peer.closed


@pytest.mark.asyncio
async def test_commit_race(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        peer.replies.extend(
            [(response(5, RECEIVED),), (response(6, OWNED),), (DISCONNECTED, ASSIGNED, response(7, ACK))]
        )
        row, _ = await sub.receive_many(2)
        result = await sub.commit(row)
        assert not result.successful
        assert result.status is CommitStatus.UNOWNED
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_lost_commit_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        peer.replies.extend([(response(5, RECEIVED),), (response(6, OWNED),), (response(7, COMMIT),)])
        row, _ = await sub.receive_many(2)
        with pytest.raises(WriteOutcomeUnknown):
            await sub.commit(row)
        assert sub.closed
        assert peer.closed
        assert len(peer.sent) == 7
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_cancel_before_and_after_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        with pytest.raises(OperationNotSupportedError):
            await sub.seek(1, POS)
        with pytest.raises(OperationNotSupportedError):
            await sub.get_heads()
        pending = asyncio.create_task(sub.receive())
        await asyncio.wait_for(peer.wrote.wait(), 1)
        queued = asyncio.create_task(sub.receive())
        await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert len(peer.sent) == 5
        assert not sub.closed
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert sub.closed
        assert peer.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_destroy_requires_service_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = Script()
    peer.ensure(URI)
    session = await session_for(monkeypatch, peer)
    try:
        handle: Any = await session.get_topic("news")
        # Destruction and channel close can both arrive before the destroy reply.
        peer.replies.append(
            (bytes.fromhex("070401006440"), bytes.fromhex("001404004107016440"), response(5, b"\x4a\x01\x40", 2))
        )
        await handle.destroy()
        assert handle.destroyed
        assert peer.closed
        assert session.capabilities.extend_topic_service_version is None
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_session_close_during_open(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = Peer()
    session = await session_for(monkeypatch, pending)
    request = asyncio.create_task(session.get_topic("opening"))
    await asyncio.wait_for(pending.wrote.wait(), 1)
    await session.close()
    with pytest.raises(ConnectionError):
        await request
    assert pending.closed


@pytest.mark.asyncio
async def test_pending_receive_closed_by_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    request = asyncio.create_task(sub.receive())
    await asyncio.wait_for(peer.wrote.wait(), 1)
    await session.close()
    with pytest.raises(ConnectionError):
        await request
    assert sub.closed
    assert peer.closed
    assert len(peer.sent) == 5


@pytest.mark.asyncio
async def test_batch_limits_and_ambiguous_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    parent, child = Script(), Script()
    parent.ensure(URI)
    child.ensure(pof.ObjectArray((URI, pof.Int64(9), pof.Int64(10), pof.Int32(2))))
    session = await session_for(monkeypatch, parent, child)
    try:
        handle: Any = await session.get_topic("news")
        pub = await handle.create_publisher(channel=1)
        with pytest.raises(BufferError):
            await pub.publish("more bytes than permitted")
        for invalid in ([], [None], [False] * (topic.LIMIT + 1)):
            with pytest.raises(ValueError):
                await pub.publish_many(invalid)
        with pytest.raises(ValueError):
            await pub.publish(False, channel=2)
        assert len(child.sent) == 4
        assert not pub.closed
        child.replies.append((response(5, PUBLISHED),))
        with pytest.raises(WriteOutcomeUnknown):
            await pub.publish(pof.Int32(42))  # response reports two positions
        assert pub.closed
        assert child.closed
        assert len(child.sent) == 5
        assert handle.active
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_close_during_child_dial(monkeypatch: pytest.MonkeyPatch) -> None:
    parent, child = Script(), Peer()
    parent.ensure(URI)
    session = await session_for(monkeypatch, parent, child)
    try:
        handle: Any = await session.get_topic("news")
        opening = asyncio.create_task(handle.create_publisher())
        await asyncio.wait_for(child.wrote.wait(), 1)
        await handle.release()
        with pytest.raises(ConnectionError):
            await opening
        assert handle.released
        assert child.closed
    finally:
        await session.close()
