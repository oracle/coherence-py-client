# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Trace properties belong to a negotiated protocol and one logical caller."""

import asyncio
from collections.abc import AsyncIterator
from contextvars import ContextVar
from typing import Any

import pytest
import pytest_asyncio

import coherence
from coherence import _extend_notice as notice
from coherence import _extend_operations as op
from coherence import _extend_wire as wire
from coherence import _pof, extend_trace, pof
from coherence.event import MapListener, SessionLifecycleEvent
from tests.unit.test_extend import CONNECTED, DOWNGRADED, V11, Peer, downgrade, extend_options
from tests.unit.test_extend_connectivity import endpoint, negotiated, redirect
from tests.unit.test_extend_listeners import managed, start, update
from tests.unit.test_extend_operations import page

PARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
OTHER = "00-11111111111111111111111111111111-1234567890123456-00"
STATE = "tenant@vendor=one,python=two"
HEADERS = _pof.encode_raw({"traceparent": PARENT, "tracestate": STATE})
REMOTE = _pof.encode_raw({"traceparent": OTHER})


@pytest.mark.parametrize(
    "parent,state",
    [
        ("", "vendor=v"),
        (PARENT.upper(), ""),
        ("01" + PARENT[2:], ""),
        (PARENT + "\n", ""),
        (PARENT[:3] + "0" * 32 + PARENT[35:], ""),
        (PARENT[:36] + "0" * 16 + PARENT[52:], ""),
        (PARENT, "tenant@1bad=value"),
        (PARENT, "1bad=value"),
        (PARENT, "x=one,x=two"),
        (PARENT, "a=x=y"),
        (PARENT, "a=bad\nheader"),
        (PARENT, "a=café"),
        (PARENT, "a="),
        (PARENT, "a=" + "x" * 257),
        (PARENT, ",".join(f"k{i}=v" for i in range(33))),
        (PARENT, "a=" + "x" * 256 + ",b=" + "y" * 252),
    ],
)
def test_malformed_context(parent: str, state: str) -> None:
    with pytest.raises(ValueError, match="Invalid Extend"):
        with extend_trace(parent, state):
            pytest.fail("entered an invalid context")


def test_scoped_headers_only() -> None:
    unrelated = ContextVar("baggage", default="private")
    request = op.Request(op.SIZE, b"", op.size)
    original = request.packet(7, 12, 1)
    with pytest.raises(TypeError), extend_trace(None):  # type: ignore[arg-type]
        pytest.fail("entered an invalid context")
    with extend_trace(PARENT, STATE):
        with extend_trace(""):
            assert request.packet(7, 12, 1) == original
        with pytest.raises(LookupError), extend_trace(OTHER):
            assert request.packet(7, 12, 1).endswith(b"\x01" + REMOTE + b"\x40")
            raise LookupError()
        packet = request.packet(7, 12, 1)
        assert packet.endswith(b"\x01" + HEADERS + b"\x40")
        assert unrelated.get().encode() not in packet
    assert request.packet(7, 12, 1) == original


@pytest.mark.parametrize(
    "kind,index",
    [
        (1, 1),
        (3, 2),
        (5, 5),
        (6, 3),
        (7, 2),
        (8, 2),
        (11, 6),
        (12, 7),
        (21, 2),
        (41, 5),
        (42, 5),
        (51, 3),
        (52, 3),
        (53, 3),
        (54, 3),
        (55, 4),
        (61, 1),
    ],
)
def test_cache_property(kind: int, index: int) -> None:
    request = op.Request(kind, b"", op.ack)
    for version in (10, 11, 12):
        plain = request.packet(7, version, 1)
        with extend_trace(PARENT, STATE):
            packet = request.packet(7, version, 1)
        expected = op.ints(index) + HEADERS if version == 12 else b""
        assert packet == wire.packet(plain[1:-1] + expected + op.ints(-1))


def test_open_and_redirect_metadata() -> None:
    with extend_trace(PARENT, STATE):
        for kind in (1, 2):
            assert wire.frame(2, kind, 2, pof.Int64(1), "x").endswith(b"\x02" + HEADERS + b"\x40")
            assert b"traceparent" not in wire.frame(2, kind, 1, pof.Int64(1), "x")
        for channel, kind, version in [(0, 1, 3), (0, 11, 3), (0, 13, 3), (0, 20, 3), (7, 7, 1)]:
            assert b"traceparent" not in wire.frame(channel, kind, version, pof.Int64(1))
    data = redirect(endpoint("next", 3002)).replace(b"\x0a\x61", b"\x07" + HEADERS + b"\x0a\x61")
    with pytest.raises(wire.Redirect) as error:
        wire.Response(data).decode(0, 3, 0, 1, wire.Response.connection, proxy_open=True)
    assert error.value.endpoints[0].port == 3002
    closed = op.ints(4, 0, _pof._INT32, 7, 1, _pof._NULL, 2) + HEADERS + op.ints(-1)
    assert notice.closed_channel(wire.Response(closed)) == 7
    with pytest.raises(ValueError):
        notice.closed_channel(wire.Response(b"\x03" + closed[1:]))


def ensure(peer: Peer, service: int = 2) -> None:
    peer.reply(2, service, 3, "channel:7#NamedCacheProtocol")
    peer.reply(0, 4, 4, pof.Int32(7), kind=14)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,service,version",
    [
        (CONNECTED, 2, 13),
        (downgrade(CacheServiceProtocol=1), 1, 13),
        (downgrade(NamedCacheProtocol=11), 2, 11),
        (downgrade(NamedCacheProtocol=12), 2, 12),
        (V11, 1, 11),
        (DOWNGRADED, 1, 10),
    ],
)
async def test_independent_negotiation(
    monkeypatch: pytest.MonkeyPatch, response: bytes, service: int, version: int
) -> None:
    peer = negotiated(redirected=True, response=response[:-1] + b"\x07" + REMOTE + b"\x40")
    first = Peer()
    first.feed(redirect(endpoint("127.0.0.1", 12346)))
    peers = iter([first, peer])
    monkeypatch.setattr(asyncio, "open_connection", lambda host, port: next(peers).connect(host, 12345))
    with extend_trace(PARENT, STATE):
        session = await coherence.Session.create(extend_options())
        async with managed(session):
            assert first.closed
            assert session.capabilities.extend_cache_service_version == service
            assert session.capabilities.extend_named_cache_version == version
            assert all(b"traceparent" not in packet for packet in first.sent + peer.sent)
            for name, versions in [("CacheServiceProtocol", (2, 1)), ("NamedCacheProtocol", (13, 10))]:
                assert _pof.encode_raw(name) + _pof.encode_raw(pof.Int32Array(versions)) in peer.sent[0]
            ensure(peer, service)
            cache = await session.get_cache("test")
            assert (HEADERS in peer.sent[2]) == (service == 2)
            peer.reply(7, version, 5, pof.Int32(42))
            assert await cache.size() == 42
            assert (HEADERS in peer.sent[-1]) == (version >= 12)
            peer.reply(2, service, 6, True)
            await cache.destroy()
            assert (HEADERS in peer.sent[-1]) == (service == 2)


def test_duplicate_protocol_selection() -> None:
    item = _pof.encode_raw("CacheServiceProtocol") + _pof.encode_raw(pof.Int32(1))
    with pytest.raises(wire.ProtocolError):
        wire.Response(op.ints(6, _pof._MAP, 2) + item * 2).versions()


@pytest.mark.parametrize(
    "metadata",
    [
        op.ints(_pof._NULL),
        op.ints(_pof._EMPTY_COLLECTION),
        _pof.encode_raw({"unknown": "x"}),
        _pof.encode_raw({"traceparent": "invalid"}),
        _pof.encode_raw({"traceparent": PARENT, "tracestate": "x" * 513}),
        op.ints(_pof._MAP, 2) + REMOTE[2:] * 2,
    ],
)
def test_bad_optional_headers_do_not_lose_a_result_or_event(metadata: bytes) -> None:
    body = bytes.fromhex("07000c004201036406") + metadata + op.ints(-1)
    assert wire.Response(body).decode(7, 12, 0, 1, op.ack) is None
    message = notice.event(wire.Response(traced_update(metadata)[2:]), 12)
    assert message and message.trace is None and message.new_value == _pof.encode("new")


def traced_update(metadata: bytes) -> bytes:
    return op.ints(7, 13, 12) + update()[3:-1] + op.ints(10) + metadata + op.ints(-1)


@pytest.mark.parametrize(
    "metadata",
    [
        op.ints(_pof._ARRAY),
        op.ints(_pof._MAP, 65),
        op.ints(_pof._MAP, -1),
        op.ints(_pof._MAP, 1, _pof._STRING, 513),
        op.ints(_pof._MAP, 1, _pof._INT32, 0),
        HEADERS[:-1],
    ],
)
def test_bad_trace_framing_rejected(metadata: bytes) -> None:
    with pytest.raises(ValueError):
        notice.event(wire.Response(traced_update(metadata)[2:]), 12)
    with pytest.raises(ValueError):
        wire.Response(bytes.fromhex("07000c004201036406") + metadata + op.ints(-1)).decode(7, 12, 0, 1, op.ack)
    with pytest.raises(ValueError):
        notice.event(wire.Response(b"\x0b" + traced_update(HEADERS)[3:]), 11)


@pytest_asyncio.fixture
async def connected(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Peer, Any]]:
    peer = negotiated(response=downgrade(NamedCacheProtocol=12))
    monkeypatch.setattr(asyncio, "open_connection", peer.connect)
    session = await coherence.Session.create(extend_options())
    async with managed(session):
        ensure(peer)
        cache = await session.get_cache("test")
        yield peer, cache


@pytest.mark.asyncio
async def test_concurrent_tasks_and_queued_cancellation(connected: tuple[Peer, Any]) -> None:
    peer, cache = connected
    with extend_trace(PARENT, STATE):
        first = await start(peer, cache.size())
        canceled = asyncio.create_task(cache.clear())
    with extend_trace(OTHER):
        second = asyncio.create_task(cache.size())
    await asyncio.sleep(0)
    canceled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await canceled
    for i in range(5, 8):
        peer.reply(7, 12, i, pof.Int32(i))
    assert await asyncio.gather(first, second, cache.size()) == [5, 6, 7]
    assert HEADERS in peer.sent[4] and REMOTE in peer.sent[5]
    assert b"traceparent" not in peer.sent[6] and len(peer.sent) == 7


@pytest.mark.asyncio
async def test_partial_trace_stays_with_origin(connected: tuple[Peer, Any]) -> None:
    peer, cache = connected
    for seq, key, cookie in [(5, "a", b"next"), (6, "b", None)]:
        fragment = page(seq, key, cookie=cookie, keys_only=True)
        peer.feed(op.ints(7, 1000, 12) + fragment[4:-1] + op.ints(9) + REMOTE + op.ints(-1))
    with extend_trace(PARENT, STATE):
        result = await cache.keys()
    with extend_trace(OTHER):
        assert [key async for key in result] == ["a", "b"]
    for request in peer.sent[4:]:
        assert request.endswith(op.ints(5) + HEADERS + op.ints(-1))
        assert REMOTE not in request
    assert b"next" in peer.sent[5]


@pytest.mark.asyncio
async def test_disconnect_after_sent_write(connected: tuple[Peer, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    peer, cache = connected
    old, fresh = negotiated(response=V11), negotiated(response=downgrade(NamedCacheProtocol=12))
    peers = iter((old, fresh))
    monkeypatch.setattr(asyncio, "open_connection", lambda host, port: next(peers).connect(host, port))
    with extend_trace(PARENT, STATE):
        pending = await start(peer, cache.put("k", "v"))
    pending.cancel()
    with pytest.raises(asyncio.CancelledError) as failure:
        await pending
    assert isinstance(failure.value.__cause__, coherence.WriteOutcomeUnknown)
    assert HEADERS in peer.sent[-1] and peer.closed
    ensure(old, 1)
    old.reply(7, 11, 5, pof.Int32(1))
    with extend_trace(OTHER):
        assert await cache.size() == 1
    assert all(b"traceparent" not in packet for packet in old.sent)
    old.reader.feed_eof()
    with pytest.raises(ConnectionError):
        await cache.size()
    ensure(fresh)
    fresh.reply(7, 12, 5, pof.Int32(2))
    with extend_trace(OTHER):
        assert await cache.size() == 2
    assert len(old.sent) == len(fresh.sent) == 5
    assert REMOTE in fresh.sent[2] and REMOTE in fresh.sent[-1]


@pytest.mark.asyncio
async def test_listener_event_and_recovery_isolation(
    connected: tuple[Peer, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    peer, cache = connected
    received: asyncio.Queue[Any] = asyncio.Queue()
    gap = asyncio.Event()
    cache.session.on(SessionLifecycleEvent.DISCONNECTED, gap.set)

    async def observe(event: Any) -> None:
        received.put_nowait((event.extend_trace, await cache.size()))

    listener = MapListener().on_any(observe)
    with extend_trace(PARENT, STATE):
        installing = await start(peer, cache.add_map_listener(listener, "k"))
        peer.reply(7, 12, 5, None)
        peer.feed(traced_update(REMOTE))
        await installing
        assert HEADERS in peer.sent[4]
        while len(peer.sent) < 6:
            await asyncio.sleep(0)
        peer.reply(7, 12, 6, pof.Int32(1))
        assert await received.get() == ((OTHER, ""), 1)
        assert b"traceparent" not in peer.sent[-1]
        fresh = negotiated(response=downgrade(NamedCacheProtocol=12))
        ensure(fresh)
        monkeypatch.setattr(asyncio, "open_connection", fresh.connect)
        peer.reader.feed_eof()
        await gap.wait()
        while len(fresh.sent) < 5:
            await asyncio.sleep(0)
        assert all(b"traceparent" not in packet for packet in fresh.sent)
        fresh.reply(7, 12, 5, None)
        await cache._events_manager._wait_ready()
        fresh.feed(traced_update(HEADERS))
        while len(fresh.sent) < 6:
            await asyncio.sleep(0)
        fresh.reply(7, 12, 6, pof.Int32(2))
        assert await received.get() == ((PARENT, STATE), 2)
        assert b"traceparent" not in fresh.sent[-1]


@pytest.mark.asyncio
async def test_bundle_trace_never_covers_a_sibling(connected: tuple[Peer, Any]) -> None:
    peer, cache = connected
    async with cache.write_bundler(max_size=2, delay_millis=60000) as writer:
        for seq in (5, 6, 7, 8):
            peer.reply(7, 12, seq, None)
        before = asyncio.create_task(writer.put("before", pof.Int32(0)))
        with extend_trace(PARENT, STATE):
            a = asyncio.create_task(writer.put("first", pof.Int32(1)))
        with extend_trace(OTHER):
            b = asyncio.create_task(writer.put("second", pof.Int32(2)))
        await asyncio.gather(before, a, b, writer.put("after", pof.Int32(3)), writer.put("last", pof.Int32(4)))
    assert len(peer.sent) == 8
    assert b"before" in peer.sent[4] and b"traceparent" not in peer.sent[4]
    assert b"first" in peer.sent[5] and HEADERS in peer.sent[5]
    assert b"second" in peer.sent[6] and REMOTE in peer.sent[6]
    assert b"last" in peer.sent[7] and b"after" in peer.sent[7] and b"traceparent" not in peer.sent[7]
    async with cache.read_bundler(max_size=2, delay_millis=60000) as reader:
        for seq in (9, 10):
            peer.reply(7, 12, seq, {})
        untraced = asyncio.create_task(reader.get("same"))
        with extend_trace(PARENT, STATE):
            assert not (await reader.get("same")).present
        assert await reader.get("other") == await untraced
    assert len(peer.sent) == 10 and HEADERS in peer.sent[8] and b"traceparent" not in peer.sent[9]


@pytest.mark.asyncio
async def test_reply_parent_never_installed(connected: tuple[Peer, Any]) -> None:
    peer, cache = connected
    peer.feed(op.ints(7, 0, 12, 0, _pof._INT64, 5, 3, _pof._INT32, 9, 6) + REMOTE + op.ints(-1))
    peer.reply(7, 12, 6, pof.Int32(10))
    assert await cache.size() == 9
    assert await cache.size() == 10
    assert all(b"traceparent" not in packet for packet in peer.sent)


@pytest.mark.asyncio
async def test_malformed_metadata_keeps_sent_write_uncertain(connected: tuple[Peer, Any]) -> None:
    peer, cache = connected
    peer.feed(op.ints(7, 0, 12, 0, _pof._INT64, 5, 3, _pof._NULL, 6, _pof._MAP, 1, -1))
    with pytest.raises(coherence.WriteOutcomeUnknown):
        await cache.put("key", "value")
    assert peer.closed and len(peer.sent) == 5
