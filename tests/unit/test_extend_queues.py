# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""QueueKey partitioning, processor results, and dedicated handle lifetimes."""

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from coherence import (
    NamedDeque,
    OperationNotSupportedError,
    QueueLifecycleEvent,
    Session,
    VerifiedExtendQueue,
    WriteOutcomeUnknown,
)
from coherence import _extend_queue_wire as wire
from coherence import _extend_wire
from coherence import _pof as pof
from tests.unit.test_extend import DOWNGRADED, ENDPOINT, V11, Peer, Script, extend_options

# Stock CE 26.10 vectors from the Go #461 queue_test.go exchange.
EMPTY = bytes.fromhex("158a0d010042ffffffffffffffffff0140")
ACCEPTED = bytes.fromhex("15890d01004200016a40")
CLOSE = bytes.fromhex("001404004107016440")
FIFO = VerifiedExtendQueue(name="fifo")
URI = "channel:7#NamedCacheProtocol"


@pytest.mark.parametrize(
    ("position", "suffix"),
    [(wire._HEAD, "bfffffffffffffffff01"), (wire._TAIL, "ffffffffffffffffff01")],
)
def test_associated_queue_key(position: int, suffix: str) -> None:
    expected = bytes.fromhex("0ddbe7ed5c15880d000041bba1d6950d0142" + suffix + "40")
    assert wire._key("fifo", position).binary == pof.encode_raw(pof.Binary(expected))


def decode(data: bytes, poll: bool) -> Any:
    result = _extend_wire.Response(pof.encode_raw(pof.Binary(data)))
    return wire._element(result) if poll else wire._offered(result)


@pytest.mark.parametrize(
    ("data", "poll", "expected"),
    [
        (ACCEPTED, False, 0),
        (bytes.fromhex("15890d01004240016a40"), False, -1),
        (bytes.fromhex("15890d01004201016b40"), False, None),
        (bytes.fromhex("15890d01004201016c40"), False, None),
        (EMPTY, True, None),
        (bytes.fromhex("158a0d01004240014c0a1542818080808080802040"), True, pof.encode(pof.Int64(2**53 + 1))),
    ],
)
def test_stock_results(data: bytes, poll: bool, expected: object) -> None:
    assert decode(data, poll) == expected
    for size in range(len(data)):
        with pytest.raises(ValueError):
            decode(data[:size], poll)
    with pytest.raises(ValueError):
        decode(data + b"\x40", poll)


@pytest.mark.parametrize(
    ("data", "poll"),
    [
        ("15890d01004200016940", False),  # status 0
        ("15890d01004200016d40", False),  # unknown status
        ("15890d010042ffffffffffffffffff01016a40", False),  # impossible success
        ("15890d02004200016a40", False),  # wrong version
        ("15890d01004100016a40", False),  # wrong width
        ("158a0d0100420040", True),  # missing element
        ("158a0d01004200014c02156440", True),  # POF null
        ("158a0d01004200014c011540", True),  # incomplete element
        ("158a0d010042ffffffffffffffffff01014c0315410040", True),  # empty with value
    ],
)
def test_invalid_results(data: str, poll: bool) -> None:
    with pytest.raises(ValueError):
        decode(bytes.fromhex(data), poll)


def test_invalid_declarations() -> None:
    with pytest.raises(ValueError):
        VerifiedExtendQueue(name="  ")
    with pytest.raises(TypeError):
        VerifiedExtendQueue(name="fifo", deque=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        replace(ENDPOINT, verified_queues=[FIFO])
    with pytest.raises(ValueError):
        replace(ENDPOINT, verified_queues=(FIFO, replace(FIFO, deque=True)))


def reply(seq: int, data: bytes) -> bytes:
    return bytes([7, 0, 10, 0, 0x42, seq, 3]) + pof.encode_raw(pof.Binary(data)) + b"\x40"


def queue_peer() -> Script:
    peer = Script(DOWNGRADED)
    peer.ensure(URI)
    peer.replies.extend([(reply(5, pof.encode(False)),), (reply(6, EMPTY),)])
    return peer


async def session_for(monkeypatch: pytest.MonkeyPatch, *others: Peer) -> Session:
    cache = Script(V11)
    cache.ensure(URI)
    peers = iter((cache, *others))
    monkeypatch.setattr(asyncio, "open_connection", lambda host, port: next(peers).connect(host, port))
    endpoint = replace(ENDPOINT, verified_queues=(FIFO, VerifiedExtendQueue(name="both", deque=True, expiry=True)))
    return await Session.create(extend_options(extend=endpoint))


@pytest.mark.asyncio
async def test_name_reservations_before_dial(monkeypatch: pytest.MonkeyPatch) -> None:
    session = await session_for(monkeypatch)
    try:
        for method, name in (
            (session.get_cache, "fifo"),
            (session.get_map, "both"),
            (session.get_deque, "fifo"),
            (session.get_queue, "both"),
            (session.get_queue, "ordinary"),
            (session.get_paged_queue, "fifo"),
        ):
            with pytest.raises(OperationNotSupportedError):
                await method(name)
        assert (await session.get_cache("ordinary")).active
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", [True, None, pof.Int32(0), "failed-peek"])
async def test_layout_refused_without_writing(monkeypatch: pytest.MonkeyPatch, probe: object) -> None:
    peer = queue_peer()
    if probe == "failed-peek":
        peer.replies[1] = (bytes.fromhex("07000a004206016140"),)
    else:
        peer.replies[0] = (reply(5, pof.encode(probe)),)
    session = await session_for(monkeypatch, peer)
    try:
        with pytest.raises(OperationNotSupportedError):
            await session.get_queue("fifo")
        assert peer.closed
        assert len(peer.sent) == (6 if probe == "failed-peek" else 5)
        assert (await session.get_cache("ordinary")).active
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_alias_and_local_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = queue_peer()
    session = await session_for(monkeypatch, peer)
    try:
        q, alias = await asyncio.gather(session.get_queue("fifo"), session.get_queue("fifo"))
        assert q is alias
        assert not isinstance(q, NamedDeque)
        assert not q.paged
        for ttl in (-1, 1):
            with pytest.raises(OperationNotSupportedError):
                await q.offer(False, ttl=ttl)
        for ttl in (-2, True, 1 << 63):
            with pytest.raises(ValueError):
                await q.append("item", ttl=ttl)
        with pytest.raises(ValueError):
            await q.offer(None)
        with pytest.raises(OperationNotSupportedError):
            await q.is_ready()
        assert len(peer.sent) == 6
        released: list[str] = []
        q.on(QueueLifecycleEvent.RELEASED, released.append)
        await alias.release()
        await q.release()
        await asyncio.sleep(0)
        assert released == ["fifo"]
        with pytest.raises(RuntimeError):
            await q.poll()
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_deque_endpoints_and_false_values(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = queue_peer()
    session = await session_for(monkeypatch, peer)
    try:
        q: Any = await session.get_deque("both")
        assert isinstance(q, NamedDeque)
        peer.replies.extend([(reply(7, ACCEPTED),), (reply(8, bytes.fromhex("15890d01004201016c40")),)])
        assert await q.offer_head(False, ttl=-1)
        assert not await q.offer_tail("", ttl=2**40)
        assert len(peer.sent) == 8
        assert peer.sent[-1].endswith(pof.encode_raw(pof.Int64(2**40)) + b"\x40\x40")
        for seq, item in enumerate((False, "", pof.Int32(0)), 9):
            data = pof.UserType(842, 1, ((0, pof.Int64(0)), (1, pof.Binary(pof.encode(item)))))
            peer.replies.append((reply(seq, pof.encode(data)),))
            result = await q.poll_tail()
            assert type(result) is type(item)
            assert result == item
    finally:
        await session.close()
    assert peer.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("poll", [False, True])
async def test_malformed_queue_row_is_not_empty(monkeypatch: pytest.MonkeyPatch, poll: bool) -> None:
    peer = queue_peer()
    peer.replies.append((reply(7, bytes.fromhex("158a0d01004200014c02156440")),))
    session = await session_for(monkeypatch, peer)
    try:
        q: Any = await session.get_queue("fifo")
        with pytest.raises(WriteOutcomeUnknown if poll else ValueError):
            await (q.poll() if poll else q.peek())
        assert q.released
        assert not q.destroyed
        assert len(peer.sent) == 7
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", ["020001004207034a0140", "020001004208034a0140", "020001004207034a0040"])
async def test_close_does_not_confirm_destroy(monkeypatch: pytest.MonkeyPatch, ack: str) -> None:
    peer = queue_peer()
    peer.replies.append((CLOSE, bytes.fromhex(ack)))
    session = await session_for(monkeypatch, peer)
    try:
        q: Any = await session.get_queue("fifo")
        events: list[str] = []
        q.on(QueueLifecycleEvent.DESTROYED, events.append)
        if ack == "020001004207034a0140":
            await q.destroy()
        else:
            with pytest.raises(WriteOutcomeUnknown):
                await q.destroy()
        await asyncio.sleep(0)
        assert q.destroyed
        assert events == ["fifo"]
        assert peer.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_cancelling_waiters_and_release_during_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = queue_peer()
    session = await session_for(monkeypatch, peer)
    try:
        q: Any = await session.get_queue("fifo")
        peer.wrote.clear()
        active = asyncio.create_task(q.poll())
        await asyncio.wait_for(peer.wrote.wait(), 1)
        for operation in (q.offer("unused"), q.destroy()):
            task = asyncio.create_task(operation)
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as error:
                await task
            assert error.value.__cause__ is None
            assert q.active
        await asyncio.wait_for(q.release(), 1)
        with pytest.raises(WriteOutcomeUnknown):
            await active
        assert len(peer.sent) == 7
        assert peer.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_peer_close_before_destroy_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    old, replacement = queue_peer(), queue_peer()
    session = await session_for(monkeypatch, old, replacement)
    try:
        q: Any = await session.get_queue("fifo")
        # The close is waiting in the response reader. It will be consumed
        # at the pre-write cancellation point in destroy.
        old.feed(CLOSE)
        with pytest.raises(RuntimeError, match="released"):
            await q.destroy()
        assert q.destroyed
        assert len(old.sent) == 6
        fresh: Any = await session.get_queue("fifo")
        await q.release()
        assert fresh.active
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_session_close_with_early_notice_and_pending_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = queue_peer()
    session = await session_for(monkeypatch, peer)
    q: Any = await session.get_queue("fifo")
    observed = asyncio.Event()
    q.on(QueueLifecycleEvent.DESTROYED, lambda name: observed.set())
    peer.replies.append((CLOSE,))
    pending = asyncio.create_task(q.destroy())
    try:
        await asyncio.wait_for(observed.wait(), 1)
        assert not pending.done()
    finally:
        await asyncio.wait_for(session.close(), 1)
    with pytest.raises(WriteOutcomeUnknown):
        await pending
    assert peer.closed


@pytest.mark.asyncio
async def test_frozen_offer_and_lost_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = queue_peer()
    session = await session_for(monkeypatch, peer)
    try:
        q: Any = await session.get_queue("fifo")
        peer.wrote.clear()
        reader = asyncio.create_task(q.peek())
        await asyncio.wait_for(peer.wrote.wait(), 1)
        data = ["original"]
        writer = asyncio.create_task(q.offer(data))
        await asyncio.sleep(0)
        data[0] = "changed"
        peer.wrote.clear()
        peer.feed(reply(7, EMPTY))
        assert await reader is None
        await asyncio.wait_for(peer.wrote.wait(), 1)
        peer.reader.feed_eof()
        with pytest.raises(WriteOutcomeUnknown):
            await writer
        assert b"original" in peer.sent[-1]
        assert b"changed" not in peer.sent[-1]
        assert q.released
        assert not q.destroyed
        assert len(peer.sent) == 8
    finally:
        await session.close()
