# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Scripted Extend replies, including recorded bodies from the CE 26.10 proxy."""

import asyncio
from collections import deque
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

import coherence
from coherence import OperationNotSupportedError as Unsupported
from coherence import _extend as client
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.event import MapLifecycleEvent, SessionLifecycleEvent
from coherence.serialization import PofSerializer

# Recorded by oracle/coherence-go-client at 88b1e9f (internal/extend/wire_test.go).
CONNECTED = bytes.fromhex(
    "0000040042010357020e000042bbfa8896da680141b4f096aa090241ebeed3230341acc5b5d3080441b3e1ddac0f"
    "0541c5c88a920e0641ed80c7f40c400e000042bcfa8896da680141baf494c50a024197def6e80f0341978ce0f007"
    "0441f9a49ae7050541facaf0d90e0641ec80c7f40c4040"
)


def downgrade(**selections: int) -> bytes:
    values = {name: pof.Int32(value) for name, value in selections.items()}
    return CONNECTED[:-1] + b"\x06" + _pof.encode_raw(values) + b"\x40"


V11 = downgrade(CacheServiceProtocol=1, NamedCacheProtocol=11)
DOWNGRADED = downgrade(NamedCacheProtocol=10, CacheServiceProtocol=1)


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
            return reply.previous()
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

    def get_extra_info(self, name: str) -> tuple[str, int]:
        assert name == "peername"
        return ("127.0.0.1", 12345)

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


class Script(Peer):
    def __init__(self, connected: bytes = CONNECTED) -> None:
        super().__init__()
        self.replies: deque[tuple[bytes, ...]] = deque()
        self.feed(connected)
        self.reply(0, 4, 2, pof.Int32(2), kind=12)

    def ensure(self, value: object) -> None:
        self.reply(2, 1, 3, value)
        self.reply(0, 4, 4, pof.Int32(7), kind=14)

    def write(self, packet: bytes) -> None:
        super().write(packet)
        if len(self.sent) > 4 and self.replies:
            for frame in self.replies.popleft():
                self.feed(frame)


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = Peer()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    stub.feed(DOWNGRADED)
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


ENDPOINT = coherence.ExtendOptions(port=12345, plaintext=True)


def extend_options(**changes: Any) -> coherence.Options:
    args: dict[str, Any] = dict(transport=coherence.Transport.EXTEND, extend=ENDPOINT, ser_format="pof")
    args.update(changes)
    return coherence.Options(**args)


@pytest.mark.parametrize("port", [True, -1, 0, 65536, 1.1, "12345"])
def test_endpoint_requires_loopback_port(port: Any) -> None:
    with pytest.raises(ValueError):
        coherence.ExtendOptions(port=port, plaintext=True)


@pytest.mark.parametrize(
    "invalid",
    [
        {"extend": None},
        {"transport": "extend"},
        {"transport": None},
        {"ser_format": "json"},
        {"pof_context": object()},
        {"scope": "other"},
        {"address": "coherence:///example:1000"},
        {"tls_options": object()},
        {"channel_options": []},
        {"session_disconnect_seconds": 3},
        {"ready_timeout_seconds": 1},
        {"verified_v1_expiry": []},
        {"request_timeout_seconds": 0},
        {"request_timeout_seconds": float("nan")},
    ],
)
def test_profiles_do_not_mix(invalid: dict[str, Any]) -> None:
    with pytest.raises((ValueError, TypeError, Unsupported)):
        extend_options(**invalid)


def test_only_explicit_plaintext_and_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError):
        coherence.ExtendOptions(port=12345, plaintext=False)
    with pytest.raises(ValueError):
        coherence.Options(extend=ENDPOINT)
    with pytest.raises(ValueError):
        coherence.Options(transport=coherence.Transport.EXTEND, extend=ENDPOINT)
    monkeypatch.setenv("COHERENCE_SERVER_ADDRESS", "coherence:///example:1000")
    monkeypatch.setenv("COHERENCE_READY_TIMEOUT", "120")
    monkeypatch.setenv("COHERENCE_SESSION_DISCONNECT_TIMEOUT", "123")
    grpc = coherence.Options()
    assert grpc.transport is coherence.Transport.GRPC
    assert grpc.ready_timeout_seconds == 120
    assert grpc.address == "coherence:///example:1000"
    assert grpc.session_disconnect_timeout_seconds == 123
    opt = extend_options()
    assert opt.address == "127.0.0.1:12345"
    assert opt.ready_timeout_seconds == opt.session_disconnect_timeout_seconds == 0
    with pytest.raises(ValueError):
        opt.channel_options = []
    with pytest.raises(ValueError):
        opt.tls_options = coherence.TlsOptions()
    with pytest.raises(ValueError, match="Session.create"):
        coherence.Session(opt)


@pytest.mark.asyncio
async def test_mixed_sessions_keep_independent_providers(peer: Peer) -> None:
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as connect,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
        patch("coherence.client._Handshake.handshake", new_callable=AsyncMock),
    ):
        connect.return_value.close = AsyncMock()
        grpc = await coherence.Session.create(coherence.Options(transport=coherence.Transport.GRPC))
        session = await coherence.Session.create(extend_options())
        try:
            assert grpc.transport is coherence.Transport.GRPC
            assert grpc.capabilities.grpc_cache_version == 0
            assert grpc.capabilities.supports("destroy")
            assert not grpc.capabilities.supports("encoded")
            assert session.transport is coherence.Transport.EXTEND
            assert session.capabilities.grpc_cache_version is None
            assert session.scope == ""
            assert session.format == "pof"
            assert session.is_ready()
            assert "transport=extend" in str(session)
            assert grpc.session_id != session.session_id
            assert connect.call_count == 1
            await grpc.close()
            assert grpc.closed
            assert not grpc.capabilities.cache_operations
            assert not session.closed
            assert not peer.closed
            with pytest.raises(Unsupported):
                _ = session.channel
        finally:
            await grpc.close()
            await session.close()
        assert peer.closed
        assert not session.is_ready()
        assert not session.capabilities.supports("get")


@pytest.mark.asyncio
async def test_failed_negotiation_does_not_probe_grpc(peer: Peer) -> None:
    peer.reader = asyncio.StreamReader()
    peer.feed(CONNECTED + b"extra")
    options = extend_options()
    with patch("coherence.client.grpc.aio.insecure_channel") as grpc:
        with pytest.raises(wire.ProtocolError):
            await coherence.Session.create(options)
        grpc.assert_not_called()
    assert peer.closed
    assert len(peer.sent) == 1


def ensure_reply(peer: Peer, request: int = 3, channel: int = 7) -> None:
    peer.reply(2, 1, request, f"channel:{channel}#NamedCacheProtocol")
    peer.reply(0, 4, request + 1, pof.Int32(channel), kind=14)


async def public_cache(peer: Peer) -> tuple[coherence.Session, coherence.NamedCache[Any, Any]]:
    session = await coherence.Session.create(extend_options())
    ensure_reply(peer)
    cache: coherence.NamedCache[Any, Any] = await session.get_cache("test")
    peer.wrote.clear()
    return session, cache


@pytest.mark.asyncio
async def test_profile_rejections_leave_cache_active(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    assert cache.name == "test"
    assert cache.options is None
    assert cache.session is session
    try:
        for argument in (
            coherence.CacheOptions(2147483648),
            coherence.CacheOptions(near_cache_options=coherence.NearCacheOptions(ttl=1000)),
        ):
            with pytest.raises((Unsupported, ValueError)):
                await session.get_cache("new", argument)
        with pytest.raises(ValueError):
            await session.get_cache("test", coherence.CacheOptions())
        for operation in ("get_queue", "get_paged_queue", "get_deque"):
            with pytest.raises(Unsupported):
                await getattr(session, operation)("name")
        assert not session.capabilities.supports("is_ready")
        with pytest.raises(Unsupported):
            await cache.is_ready()
        for name in ("entry", "key", "value"):
            assert session.capabilities.supports(name + "_pages")
            assert session.capabilities.supports(name + "_pager")
        assert {"writable_view", "updating_view", "proposed_view"} <= session.capabilities.cache_operations
        assert not session.capabilities.supports("ordered_pages")
        with pytest.raises(Unsupported):
            cache.ordered_pages(5, target="key")
        for pager in (cache.entry_pager, cache.key_pager, cache.value_pager):
            assert isinstance(pager(5), coherence.QueryPager)
        for ttl in (-2, 2147483648, False):
            with pytest.raises(ValueError):
                await cache.put("a", "b", ttl=ttl)
        with pytest.raises(Unsupported):
            _ = cache.cache_service_info
        session.on(SessionLifecycleEvent.RECONNECTED, lambda: None)
        assert len(peer.sent) == 4
        assert cache.active
        peer.reply(7, 10, 5, {})
        assert await cache.lookup("missing") == coherence.ReadResult(False, None)
        cache.on(MapLifecycleEvent.DESTROYED, lambda name: None)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_stale_call_and_release_cannot_affect_reused_channel(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    closed: list[str] = []
    released: list[str] = []
    session.on(SessionLifecycleEvent.CONNECTED, lambda: closed.append("connected"))
    session.on(SessionLifecycleEvent.CLOSED, lambda: closed.append("closed"))
    session.on(MapLifecycleEvent.RELEASED, released.append)
    cache.on(MapLifecycleEvent.RELEASED, lambda name: released.append("alias-" + name))
    assert cache is await session.get_map(cache.name)
    peer.draining.clear()
    async with asyncio.timeout(2):
        release = asyncio.create_task(cache.release())
        await peer.wrote.wait()
        ensure_reply(peer, 5)
        acquire: asyncio.Task[coherence.NamedCache[Any, Any]] = asyncio.create_task(session.get_cache("test"))
        await asyncio.sleep(0)
        stale = asyncio.create_task(cache.put("late", "v"))
        await asyncio.sleep(0)
        peer.draining.set()
        await release
        fresh = await acquire
        with pytest.raises(RuntimeError, match="released"):
            await stale
        await cache.release()
        assert len(peer.sent) == 7
        assert fresh is not cache
        assert cache.released
        assert not cache.destroyed
        assert fresh.active
        assert released == ["test", "alias-test"]
        peer.reply(7, 10, 7, {})
        assert await fresh.get("key") is None
        await asyncio.gather(session.close(), session.close())
        await fresh.release()
    assert fresh.released
    assert not fresh.destroyed
    assert len(peer.sent) == 8
    assert closed == ["connected", "closed"]
    assert released == ["test", "alias-test", "test"]
    with pytest.raises(RuntimeError, match="closed"):
        await session.get_cache("test")


@pytest.mark.asyncio
async def test_inputs_freeze_before_admission_and_waiter_deadline_is_local(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    codec = PofSerializer()
    values = ["original"]
    expected = codec.serialize(values)
    try:
        async with asyncio.timeout(2):
            read = asyncio.create_task(cache.get("block"))
            await peer.wrote.wait()
            write = asyncio.create_task(cache.put("k", values))
            await asyncio.sleep(0)
            values[0] = "replaced"
            async with coherence.request_timeout(0.02):
                with pytest.raises(TimeoutError):
                    await cache.remove("no-dispatch")
            assert len(peer.sent) == 5
            assert cache.active
            peer.reply(7, 10, 5, {})
            peer.reply(7, 10, 6, pof.Binary(codec.serialize("old")))
            assert await read is None
            assert await write == "old"
            assert expected in peer.sent[5]
            assert codec.serialize(values) not in peer.sent[5]
            assert peer.sent[5].endswith(b"\x04\x61\x40")
            peer.reply(7, 10, 7, pof.Binary(codec.serialize(None)))
            assert await cache.remove("k") is None
            assert peer.sent[6].endswith(b"\x02\x61\x40")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_observed_idle_eof_retires_without_sending_mutation(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.reader.feed_eof()
    with pytest.raises(ConnectionError) as failure:
        await cache.put("k", "v")
    assert not isinstance(failure.value, coherence.WriteOutcomeUnknown)
    assert not session.closed
    assert not session.is_ready()
    assert cache.active
    assert peer.closed
    assert len(peer.sent) == 4
    await session.close()


@pytest.mark.asyncio
async def test_failure_retires_wire_channels_without_replay(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, first = await public_cache(peer)
    ensure_reply(peer, 5, 8)
    second: coherence.NamedMap[str, str] = await session.get_map("another")
    peer.reply(7, 10, 7, pof.Binary(b"invalid"))
    with pytest.raises(coherence.WriteOutcomeUnknown):
        await first.put("k", "v")
    assert first.active
    assert second.active
    assert not session.closed
    assert not session.is_ready()
    assert not session.capabilities.cache_operations
    new = Peer()
    monkeypatch.setattr(asyncio, "open_connection", new.connect)
    new.feed(DOWNGRADED)
    new.reply(0, 4, 2, pof.Int32(3), kind=12)
    new.reply(3, 1, 3, "channel:9#NamedCacheProtocol")
    new.reply(0, 4, 4, pof.Int32(9), kind=14)
    new.reply(9, 10, 5, {})
    assert await second.get("k") is None
    assert len(new.sent) == 5
    assert session.capabilities.extend_generation == 2
    assert session.is_ready()
    await session.close()
    assert peer.closed
    assert len(peer.sent) == 7


@pytest.mark.asyncio
async def test_public_cancellation_retains_uncertainty_only_after_dispatch(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.draining.clear()
    async with asyncio.timeout(2):
        write = asyncio.create_task(cache.put("k", "v"))
        await peer.wrote.wait()
        waiting = asyncio.create_task(cache.remove("k"))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError) as before:
            await waiting
        assert before.value.__cause__ is None
        assert cache.active
        write.cancel()
        with pytest.raises(asyncio.CancelledError) as after:
            await write
        assert isinstance(after.value.__cause__, coherence.WriteOutcomeUnknown)
        assert not session.closed
        assert not session.is_ready()
        assert peer.closed
        assert cache.active
        assert len(peer.sent) == 5
        await session.close()


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_grpc_lookup_preserves_presence_without_near_reads(version: int) -> None:
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as connect,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
        patch("coherence.client._wait_for_cache", new_callable=AsyncMock),
    ):
        connect.return_value.close = AsyncMock()
        session = coherence.Session(coherence.Options(ser_format="pof"))
        try:
            session._handshake._protocol_version = version
            assert session.transport is coherence.Transport.GRPC
            assert session.capabilities.grpc_cache_version == version
            assert session.capabilities.supports("lookup")
            assert session.capabilities.supports("encoded")
            assert session.capabilities.supports("continuous_aggregation") == bool(version)
            assert session.capabilities.supports("ordered_pages") == bool(version)
            kind = NamedCacheClientV1 if version else NamedCacheClient
            cache = object.__new__(kind)
            with patch.object(cache, "_get_remote", new_callable=AsyncMock) as remote:
                remote.side_effect = lambda key, missing: missing if key == "absent" else None
                assert await cache.lookup("absent") == coherence.ReadResult(False, None)
                assert await cache.lookup("nullable") == coherence.ReadResult(True, None)
                assert remote.await_count == 2
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_close_during_cache_accept_cannot_publish_a_handle(peer: Peer) -> None:
    session = await coherence.Session.create(extend_options())
    peer.reply(2, 1, 3, "channel:7#NamedCacheProtocol")
    async with asyncio.timeout(2):
        acquiring: asyncio.Task[coherence.NamedCache[str, str]] = asyncio.create_task(session.get_cache("test"))
        while len(peer.sent) < 4:
            await asyncio.sleep(0)
        await session.close()
        peer.reply(0, 4, 4, pof.Int32(7), kind=14)
        with pytest.raises(ConnectionError, match="closed"):
            await acquiring
    assert not session._caches
    assert len(peer.sent) == 4
