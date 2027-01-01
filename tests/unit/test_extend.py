# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Scripted Extend replies, including recorded bodies from the CE 26.10 proxy."""

import asyncio

import pytest
import pytest_asyncio

from coherence import _extend as client
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence.serialization import PofSerializer

# Recorded by oracle/coherence-go-client at 88b1e9f (internal/extend/wire_test.go).
CONNECTED = bytes.fromhex(
    "0000040042010357020e000042bbfa8896da680141b4f096aa090241ebeed3230341acc5b5d3080441b3e1ddac0f"
    "0541c5c88a920e0641ed80c7f40c400e000042bcfa8896da680141baf494c50a024197def6e80f0341978ce0f007"
    "0441f9a49ae7050541facaf0d90e0641ec80c7f40c4040"
)


@pytest.mark.parametrize(
    ("body", "request_id", "key", "value"),
    [
        ("acaecac403000a004205035b0040", 5, "missing", None),
        ("acaecac403000a004206035b014c07154e047a65726f4c0315410040", 6, "zero", "154100"),
        ("acaecac403000a004207035b014c0b154e086e756c6c61626c654c02156440", 7, "nullable", "1564"),
        ("acaecac403000a004208036440", 8, None, None),
    ],
)
def test_java_cache_response(body: str, request_id: int, key: str | None, value: str | None) -> None:
    def result(reply: wire.Response) -> pof.PofFrame | None:
        if key is None:
            reply.acknowledged()
            return None
        return reply.singleton(PofSerializer().serialize_key(key))

    def parse(data: bytes) -> pof.PofFrame | None:
        return wire.Response(data).decode(474565548, 10, 0, request_id, result)

    packet = bytes.fromhex(body)
    assert parse(packet) == (None if value is None else pof.PofFrame(bytes.fromhex(value)))
    for length in range(len(packet)):
        with pytest.raises(ValueError):
            parse(packet[:length])
    with pytest.raises(wire.ProtocolError, match="Trailing"):
        parse(packet + b"\x00")


@pytest.mark.parametrize(
    "body",
    [
        "08000a004201035b0040",  # another channel
        "07010a004201035b0040",  # wrong kind
        "070009004201035b0040",  # wrong version
        "07000a004202035b0040",  # wrong request
        "07000a004101035b0040",  # wrong ID width
        "07000a00420140",  # no result
        "07000a004201036440",  # scalar null instead of map
        "07000a004201035b014c04154e01614c02156440",  # foreign key
        "07000a004201035b02" + "4c04154e016b4c021564" * 2 + "40",  # duplicate
        "07000a004201035b014c04154e016b4c02006440",  # wrong external marker
        "07000a004201035b014c04154e016b6440",  # no Binary
        "07000a004201035b014c04154e016b4c7f156440",  # truncated Binary
    ],
)
def test_invalid_get_all(body: str) -> None:
    key = PofSerializer().serialize_key("k")
    with pytest.raises(ValueError):
        wire.Response(bytes.fromhex(body)).decode(7, 10, 0, 1, lambda r: r.singleton(key))


@pytest.mark.parametrize("index", [2, 8, 9, -1])
def test_invalid_negotiation(index: int) -> None:
    bad = bytearray(CONNECTED)
    bad[index] += 1
    with pytest.raises(ValueError):
        wire.Response(bytes(bad)).decode(0, 3, 0, 1, wire.Response.connection)


@pytest.mark.parametrize(
    "data", [b"\x40", b"\x00", b"\x81\x00", b"\x80" * 5, b"\xff\xff\xff\xff\x10", _pof._packed_bytes((16 << 20) + 1)]
)
@pytest.mark.asyncio
async def test_invalid_frame_prefix(data: bytes) -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    # A malformed length must fail without waiting for the body or EOF.
    async with asyncio.timeout(1):
        with pytest.raises(ValueError):
            await wire.read_frame(reader)


class Peer:
    """Fragmented StreamReader input and a controllable write/drain boundary."""

    def __init__(self) -> None:
        self.reader = asyncio.StreamReader()
        self.sent: list[bytes] = []
        self.wrote = asyncio.Event()
        self.draining = asyncio.Event()
        self.draining.set()
        self.transport = self
        self.closed = False

    async def connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, "Peer"]:
        assert (host, port) == ("127.0.0.1", 12345)
        return self.reader, self

    def feed(self, body: bytes) -> None:
        self.reader.feed_data(_pof._packed_bytes(len(body)) + body)

    def reply(self, channel: int, version: int, request: int, result: object, kind: int = 0) -> None:
        self.feed(bytes([channel, kind, version, 0, 0x42, request, 3]) + _pof.encode_raw(result) + b"\x40")

    def write(self, packet: bytes) -> None:
        assert not self.closed
        self.sent.append(packet)
        self.wrote.set()

    async def drain(self) -> None:
        await self.draining.wait()

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    abort = close

    async def wait_closed(self) -> None:
        assert self.closed


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = Peer()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    stub.feed(CONNECTED)
    stub.reply(0, 4, 2, pof.Int32(2), kind=12)
    return stub


async def opened(peer: Peer) -> tuple[client.Session, client.Cache]:
    session = await client.Session.connect(12345)
    peer.reply(2, 1, 3, "channel:7#NamedCacheProtocol")
    peer.reply(0, 4, 4, pof.Int32(7), kind=14)
    cache = await session.ensure("test")
    peer.wrote.clear()
    return session, cache


@pytest.mark.asyncio
async def test_single_flight_and_one_way_release(peer: Peer) -> None:
    session, cache = await opened(peer)
    assert await session.ensure("test") is cache
    peer.reply(7, 10, 5, None)
    peer.reply(7, 10, 6, {pof.Binary(bytes.fromhex("154e016b")): pof.Binary(b"\x15\x64")})
    peer.reply(7, 10, 7, None)
    assert await asyncio.gather(cache.put("k", None), cache.lookup("k"), cache.remove("k")) == [
        None,
        pof.PofFrame(b"\x15\x64"),
        None,
    ]
    await cache.release()
    await cache.release()
    assert len(peer.sent) == 8
    assert peer.sent[-1] == bytes.fromhex("0700140300410740")
    await session.close()
    with pytest.raises(ConnectionError):
        await session.ensure("test")


@pytest.mark.parametrize(
    "uri",
    [
        "channel:0#NamedCacheProtocol",
        "channel:07#NamedCacheProtocol",
        "channel:2147483648#NamedCacheProtocol",
        "channel:2#NamedCacheProtocol",
        "channel:7#NamedCacheProtocol",
        "channel:8#CacheServiceProtocol",
        "8",
    ],
)
@pytest.mark.asyncio
async def test_invalid_or_reused_channel(peer: Peer, uri: str) -> None:
    session, _ = await opened(peer)
    peer.reply(2, 1, 5, uri)
    with pytest.raises(wire.ProtocolError):
        await session.ensure("other")
    assert peer.closed and len(peer.sent) == 5


@pytest.mark.asyncio
async def test_wrong_channel_accepted(peer: Peer) -> None:
    session = await client.Session.connect(12345)
    peer.reply(2, 1, 3, "channel:7#NamedCacheProtocol")
    peer.reply(0, 4, 4, pof.Int32(8), kind=14)
    with pytest.raises(wire.ProtocolError, match="Wrong cache channel"):
        await session.ensure("test")
    assert peer.closed


@pytest.mark.asyncio
async def test_rejected_before_send(peer: Peer) -> None:
    session, cache = await opened(peer)
    with pytest.raises(ValueError):
        await cache.put(None, "v")
    with pytest.raises(ValueError):
        await cache.put("k", 1)  # ambiguous width
    with pytest.raises(_pof.LimitError):
        await cache.put("k", "x" * (16 << 20))
    assert len(peer.sent) == 4 and not peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_cancel_waiter_without_dispatch(peer: Peer) -> None:
    session, cache = await opened(peer)
    async with asyncio.timeout(2):
        first = asyncio.create_task(cache.lookup("k"))
        await peer.wrote.wait()
        waiting = asyncio.create_task(cache.remove("k"))
        await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        peer.reader.feed_data(bytes.fromhex("0a07000a00"))
        await asyncio.sleep(0)
        assert not first.done()
        peer.reader.feed_data(bytes.fromhex("4205035b0040"))
        assert await first is None
    assert len(peer.sent) == 5 and not peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_cancel_drain_retires_session(peer: Peer) -> None:
    session, cache = await opened(peer)
    peer.draining.clear()
    async with asyncio.timeout(2):
        write = asyncio.create_task(cache.put("k", "v"))
        await peer.wrote.wait()
        write.cancel()
        with pytest.raises(asyncio.CancelledError) as error:
            await write
    assert isinstance(error.value.__cause__, client.UncertainWrite)
    assert peer.closed and len(peer.sent) == 5
    with pytest.raises(ConnectionError):
        await session.ensure("test")


@pytest.mark.parametrize("failure", ["timeout", "eof", "peer", "id", "result"])
@pytest.mark.asyncio
async def test_no_replay_after_lost_confirmation(peer: Peer, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    session, cache = await opened(peer)
    if failure == "timeout":
        monkeypatch.setattr(client, "_TIMEOUT", 0.05)
    elif failure == "eof":
        peer.reader.feed_data(b"\x05\x07")
        peer.reader.feed_eof()
    elif failure == "peer":
        peer.feed(bytes.fromhex("07000a0042050161036440"))
    elif failure == "id":
        peer.reply(7, 10, 6, None)
    else:
        peer.reply(7, 10, 5, "wrong")
    with pytest.raises(client.UncertainWrite) as error:
        await cache.remove("k")
    if failure == "peer":
        assert isinstance(error.value.__cause__, wire.Rejected)
    assert peer.closed and len(peer.sent) == 5
    with pytest.raises(ConnectionError):
        await cache.lookup("k")
    await session.close()


@pytest.mark.asyncio
async def test_close_while_waiting_for_write_reply(peer: Peer) -> None:
    session, cache = await opened(peer)
    async with asyncio.timeout(2):
        task = asyncio.create_task(cache.put("k", "value"))
        await peer.wrote.wait()
        await session.close()
        peer.reply(7, 10, 5, None)
        with pytest.raises(client.UncertainWrite):
            await task
    assert len(peer.sent) == 5


@pytest.mark.asyncio
async def test_failed_connect_closes_transport(peer: Peer) -> None:
    peer.reader = asyncio.StreamReader()
    peer.feed(CONNECTED + b"\x40")
    with pytest.raises(wire.ProtocolError, match="Trailing"):
        await client.Session.connect(12345)
    assert peer.closed and len(peer.sent) == 1


@pytest.mark.asyncio
async def test_admission_budget_prevents_late_dispatch(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await opened(peer)
    monkeypatch.setattr(client, "_TIMEOUT", 0)
    with pytest.raises(TimeoutError, match="before dispatch"):
        await cache.remove("k")
    assert len(peer.sent) == 4 and not peer.closed
    await session.close()
