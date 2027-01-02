# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Endpoint selection, authentication boundaries and connection ownership."""

import asyncio
import ssl
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from coherence import ExtendOptions, ExtendTLS, OperationNotSupportedError, WriteOutcomeUnknown, _extend_client
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence._extend_route import Route, _DialFailed
from coherence.serialization import PofSerializer
from coherence.transport import _Endpoint
from tests.unit.test_extend import (
    CONNECTED,
    DOWNGRADED,
    ENDPOINT,
    V11,
    Peer,
    ensure_reply,
    extend_options,
    public_cache,
)

TLS = ExtendTLS(server_name="extend.test")


@pytest.mark.parametrize(
    "params",
    [
        {"tls": TLS, "plaintext": True},
        {"tls": True},
        {"plaintext": True, "identity_token": b"opaque"},
        {"tls": TLS, "identity_token": bytearray(b"opaque")},
        {"tls": TLS, "identity_token": b""},
        {"tls": TLS, "identity_token": bytes((8 << 20) + 1)},
        {"tls": TLS, "cluster": "test"},
        {"tls": TLS, "proxy_service": "a:b:c"},
        {"tls": TLS, "proxy_service": ":SecureProxy"},
        {"tls": TLS, "proxy_service": " "},
        {"tls": TLS, "proxy_service": "a", "cluster": "bad\ncluster"},
        {"tls": TLS, "host": "bad/host"},
        {"tls": TLS, "host": "host.."},
        {"plaintext": True, "host": "localhost"},
        {"plaintext": True, "host": "192.0.2.10"},
    ],
)
def test_invalid_configuration(params: dict[str, Any]) -> None:
    with pytest.raises((ValueError, TypeError)):
        ExtendOptions(port=12345, **params)


def test_authority_and_scope() -> None:
    with pytest.raises(ValueError):
        ExtendTLS(server_name="*")
    with pytest.raises(ValueError):
        ExtendTLS(server_name="server", cert_file="client.pem")
    with pytest.raises(ValueError):
        ExtendTLS(server_name="server", ca_file="")
    with pytest.raises(ValueError):
        extend_options(extend=ExtendOptions(port=1, tls=TLS, proxy_service="tenant:SecureProxy"), scope="tenant")
    assert str(_Endpoint("::1", 7000, 3)) == "[::1]:7000/3"
    assert str(_Endpoint("Server.test", 7000)) == "server.test:7000"


def endpoint(host: str, port: int) -> _pof.ObjectArray:
    return _pof.ObjectArray((host, pof.Int32(port)))


def redirect(*addresses: _pof.ObjectArray) -> bytes:
    return (
        bytes.fromhex("000004004201016103030000")
        + _pof.encode_raw("com.tangosol.net.messaging.ConnectionException")
        + b"\x01"
        + _pof.encode_raw("redirect")
        + bytes.fromhex("02564e01036162630364400a610b")
        + _pof.encode_raw(list(addresses))
        + b"\x40"
    )


def decode(data: bytes) -> None:
    wire.Response(data).decode(0, 3, 0, 1, wire.Response.connection, proxy_open=True)


@pytest.mark.parametrize(
    "encoded, base, sub",
    [
        (65535, 65535, 0),
        (-65545, 1, 8),
        (-2147483648, 32767, 65535),
        (2147483639, 32768, 8),
        (1018167287, 50000, 8),
        (65536, 65534, 65535),
    ],
)
def test_java_multiplexed_ports(encoded: int, base: int, sub: int) -> None:
    # Stock CE 26.10 MultiplexedSocketProvider.getPort(base, sub).
    address = endpoint("proxy", encoded)
    directory = wire.Response(_pof.encode_raw(address))
    expected = _Endpoint("proxy", base, sub)
    assert directory.lookup() == expected
    packet = redirect(address)
    with pytest.raises(wire.Redirect) as result:
        decode(packet)
    assert result.value.endpoints == [expected]


def test_invalid_multiplexed_ports() -> None:
    with pytest.raises(ValueError):
        ExtendOptions(port=65535, tls=TLS, cluster="cluster", proxy_service="service")
    for port in (-9, 1018167295):  # Ephemeral base 0 or subport 0
        directory = wire.Response(_pof.encode_raw(endpoint("proxy", port)))
        with pytest.raises(ValueError):
            directory.lookup()


def test_only_complete_correlated_redirect_accepted() -> None:
    data = redirect(endpoint("one", 3001), endpoint("two", ~((3002 << 16) | 4)))
    with pytest.raises(wire.Redirect) as error:
        decode(data)
    assert error.value.endpoints == [_Endpoint("one", 3001), _Endpoint("two", 3002, 4)]
    for i in range(len(data)):
        with pytest.raises((ValueError, wire.Rejected)):
            decode(data[:i])
    for malformed in (
        data + b"\x40",
        data.replace(b"ConnectionException", b"ConnectionRejection"),
        data.replace(b"\x42\x01", b"\x42\x02", 1),
        data.replace(b"\x0a\x61", b"\x0a\x60"),
        redirect(),
        redirect(*[endpoint("address", n + 1) for n in range(33)]),
        redirect(endpoint("one", 0)),
        redirect(endpoint("two", ~(3002 << 16))),
        redirect(endpoint("/bad", 3002)),
    ):
        with pytest.raises((ValueError, wire.Rejected)):
            decode(malformed)
    ordinary = wire.Response(data)
    with pytest.raises(wire.Rejected):
        ordinary.decode(0, 3, 0, 1, wire.Response.connection)
    missing_echo = wire.Response(CONNECTED)
    with pytest.raises(wire.ProtocolError):
        missing_echo.decode(0, 3, 0, 1, wire.Response.connection, redirected=True)


def negotiated(*, redirected: bool = False, response: bytes = V11) -> Peer:
    peer = Peer()
    peer.feed(response[:-1] + b"\x0a\x61\x40" if redirected else response)
    peer.reply(0, 4, 2, pof.Int32(2), kind=12)
    return peer


@pytest.mark.asyncio
async def test_directory_is_separate_and_identity_only_on_tls_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    token = b"test-private-token"
    opts = ExtendOptions(port=7574, tls=TLS, proxy_service="SecureProxy", cluster="test", identity_token=token)
    assert "test-private-token" not in repr(opts)
    route = Route(opts, "tenant")
    directory = negotiated(response=CONNECTED)
    directory.reply(2, 1, 3, endpoint("first", 3001))
    first = Peer()
    first.feed(redirect(endpoint("refused", 3002), endpoint("second", 3003)))
    second = negotiated(redirected=True, response=DOWNGRADED)
    ensure_reply(second)
    streams = AsyncMock(
        side_effect=[(directory.reader, directory), (first.reader, first), _DialFailed(), (second.reader, second)]
    )
    monkeypatch.setattr(route, "_streams", streams)
    connection = await route.connect(PofSerializer(), asyncio.get_running_loop().time() + 2)
    await connection.ensure("cache")
    assert [call.args for call in streams.await_args_list] == [
        (_Endpoint("127.0.0.1", 7574, 3), True),
        (_Endpoint("first", 3001), False),
        (_Endpoint("refused", 3002), False),
        (_Endpoint("second", 3003), False),
    ]
    assert connection.cache_version == 10
    assert directory.closed
    assert first.closed
    assert token not in b"".join(directory.sent)
    assert b"NameServiceProtocol" in directory.sent[1]
    assert _pof.encode_raw("tenant:SecureProxy") in directory.sent[2]
    assert _pof.encode_raw("tenant:SecureProxy") in second.sent[0]
    assert b"\x0a\x61\x0b\x61\x40" in second.sent[0]
    for index, field in ((0, 4), (1, 3), (3, 2)):
        assert bytes([field]) + _pof.encode_raw(token) in second.sent[index]
    assert token not in second.sent[2]
    await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["loop", "duplicate", "recursive", "tls", "plaintext"])
async def test_no_unsafe_redirect(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    first = Peer()
    second = Peer()
    address = endpoint("127.0.0.1", 3001)
    other = endpoint("127.0.0.1", 3002)
    if failure == "loop":
        other = endpoint("127.0.0.1", 12345)
    elif failure == "duplicate":
        other = address
    elif failure == "plaintext":
        other = endpoint("192.0.2.1", 3002)
    first.feed(redirect(address, other))
    second.feed(redirect(endpoint("127.0.0.1", 3003)))
    route = Route(ExtendOptions(port=12345, tls=TLS) if failure == "tls" else ENDPOINT, "")
    streams = AsyncMock(
        side_effect=[
            (first.reader, first),
            ssl.SSLCertVerificationError() if failure == "tls" else (second.reader, second),
        ]
    )
    monkeypatch.setattr(route, "_streams", streams)
    codec = PofSerializer()
    deadline = asyncio.get_running_loop().time() + 2
    expected = ssl.SSLCertVerificationError if failure == "tls" else ValueError
    with pytest.raises(expected):
        await route.connect(codec, deadline)
    assert first.closed
    assert streams.await_count == (2 if failure in ("recursive", "tls") else 1)
    if failure == "recursive":
        assert second.closed


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = negotiated(response=DOWNGRADED)
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    return stub


@pytest.mark.asyncio
async def test_admission_bounded_by_count_and_frozen_bytes(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    monkeypatch.setattr(_extend_client, "_MAX_PENDING", 2)
    async with asyncio.timeout(2):
        active = asyncio.create_task(cache.get("key"))
        await peer.wrote.wait()
        pending = asyncio.create_task(cache.put("second", "value"))
        await asyncio.sleep(0)
        with pytest.raises(BufferError):
            await cache.remove("third")
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        monkeypatch.setattr(_extend_client, "_MAX_PENDING_BYTES", 64)
        with pytest.raises(BufferError):
            await cache.put("key", "x" * 64)
        assert len(peer.sent) == 5
        peer.reply(7, 10, 5, {})
        assert await active is None
        peer.reply(7, 10, 6, None)
        assert await cache.put("second", "value") is None
        assert len(peer.sent) == 6
    await session.close()


@pytest.mark.asyncio
async def test_close_interrupts_mutation_and_rejects_waiter(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with asyncio.timeout(2):
        write = asyncio.create_task(cache.put("one", "sent"))
        await peer.wrote.wait()
        waiting = asyncio.create_task(cache.remove("two"))
        await asyncio.sleep(0)
        await session.close()
        with pytest.raises(WriteOutcomeUnknown):
            await write
        with pytest.raises(ConnectionError):
            await waiting
    assert cache.released
    assert len(peer.sent) == 5
    assert peer.closed


@pytest.mark.asyncio
async def test_caller_cancellation_wins_over_simultaneous_session_close(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with asyncio.timeout(2):
        write = asyncio.create_task(cache.put("key", "value"))
        await peer.wrote.wait()
        write.cancel()
        await session.close()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await write
    assert isinstance(cancelled.value.__cause__, WriteOutcomeUnknown)
    assert peer.closed
    assert len(peer.sent) == 5


@pytest.mark.asyncio
async def test_late_loss_and_release_during_outage(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    assert isinstance(session, _extend_client.ExtendSession)
    physical = session._connection
    assert physical is not None
    stale = physical.on_retire
    assert stale is not None
    peer.reader.set_exception(ConnectionResetError())
    with pytest.raises(ConnectionError):
        await cache.remove("unsent")
    assert len(peer.sent) == 4
    assert not session.is_ready()
    later = negotiated(response=DOWNGRADED)
    connect = AsyncMock(return_value=(later.reader, later))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    await cache.release()
    assert cache.released
    connect.assert_not_awaited()
    ensure_reply(later)
    new = await session.get_cache(cache.name)
    assert new is not cache
    stale()
    await cache.release()
    assert session.capabilities.extend_generation == 2
    later.reply(7, 10, 5, {})
    assert await new.get("active") is None
    assert len(later.sent) == 5
    await session.close()


@pytest.mark.asyncio
async def test_cancelled_release_closes_orphan_before_reuse(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with asyncio.timeout(2):
        running = asyncio.create_task(cache.get("key"))
        await peer.wrote.wait()
        release = asyncio.create_task(cache.release())
        await asyncio.sleep(0)
        assert cache.released
        release.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release
        peer.reply(7, 10, 5, {})
        assert await running is None
        ensure_reply(peer, 6)
        replacement = await session.get_cache(cache.name)
        assert replacement.active
        assert peer.sent[5] == bytes.fromhex("0700140300410740")
        assert len(peer.sent) == 8
        await session.close()


@pytest.mark.asyncio
async def test_close_joins_recovery_negotiation(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    peer.reader.feed_eof()
    with pytest.raises(ConnectionError):
        await cache.get("key")
    newer = Peer()
    monkeypatch.setattr(asyncio, "open_connection", newer.connect)
    async with asyncio.timeout(2):
        recovery = asyncio.create_task(cache.put("key", "never"))
        await newer.wrote.wait()
        await session.close()
        assert newer.closed
        with pytest.raises(ConnectionError):
            await recovery
        assert not session.is_ready()
        assert len(newer.sent) == 1
        assert cache.released
        assert session.capabilities.extend_generation is None


@pytest.mark.asyncio
async def test_budget_includes_recovery_and_rebinding(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    import coherence

    session, cache = await public_cache(peer)
    peer.reader.feed_eof()
    with pytest.raises(ConnectionError):
        await cache.get("key")
    restored = negotiated()
    monkeypatch.setattr(asyncio, "open_connection", restored.connect)
    async with asyncio.timeout(2):
        async with coherence.request_timeout(0.05):
            with pytest.raises(TimeoutError):
                await cache.put("never", "sent")
        assert restored.closed
        assert len(restored.sent) == 3
        assert cache.active
        assert not session.is_ready()
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection",
    [
        {},
        {"NamedCacheProtocol": pof.Int32(9)},
        {"CacheServiceProtocol": pof.Int32(2)},
        {"NamedCacheProtocol": pof.Int32(12)},
        {"NamedCacheProtocol": pof.Int64(10)},
        {"CacheServiceProtocol": pof.Int32(10)},
        {"NamedCacheProtocol": pof.Int32(10), "other": pof.Int32(10)},
    ],
)
async def test_invalid_cache_negotiation(monkeypatch: pytest.MonkeyPatch, selection: dict[str, object]) -> None:
    stub = negotiated(response=CONNECTED[:-1] + b"\x06" + _pof.encode_raw(selection) + b"\x40")
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    with pytest.raises(wire.ProtocolError):
        await Route(ENDPOINT, "").connect(PofSerializer(), asyncio.get_running_loop().time() + 2)
    assert stub.closed and len(stub.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("version, result", [(10, True), (11, None), (11, pof.Int32(1))])
async def test_malformed_ready_response_retires_connection(
    monkeypatch: pytest.MonkeyPatch, version: int, result: object
) -> None:
    stub = negotiated()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    session, cache = await public_cache(stub)
    try:
        stub.reply(7, version, 5, result)
        with pytest.raises(wire.ProtocolError):
            await cache.is_ready()
        assert stub.closed and not session.capabilities.supports("is_ready")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_readiness_uses_current_connection_even_when_channel_ids_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    first, legacy, restored = negotiated(), negotiated(response=DOWNGRADED), negotiated()
    peers = iter((first, legacy, restored))
    monkeypatch.setattr(asyncio, "open_connection", lambda host, port: next(peers).connect(host, port))
    session, cache = await public_cache(first)
    try:
        assert session.capabilities.supports("is_ready")
        assert session.capabilities.extend_named_cache_version == 11
        waiting = asyncio.create_task(cache.is_ready())
        await asyncio.wait_for(first.wrote.wait(), 1)
        assert first.sent[-1] == bytes.fromhex("07073d0b00420540")
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert first.closed and session.capabilities.extend_named_cache_version is None

        # IsReady itself redials. Reject locally before ensuring a channel or sending request 61.
        with pytest.raises(OperationNotSupportedError):
            await cache.is_ready()
        assert len(legacy.sent) == 2 and session.capabilities.extend_named_cache_version == 10
        assert not session.capabilities.supports("is_ready")
        ensure_reply(legacy)
        legacy.reply(7, 10, 5, pof.Int32(42))
        assert await cache.size() == 42
        legacy.reader.feed_eof()
        with pytest.raises(ConnectionError):
            await cache.get("key")

        ensure_reply(restored)
        restored.reply(7, 11, 5, False)
        assert await cache.is_ready() is False
        assert session.capabilities.supports("is_ready")
        assert session.capabilities.extend_generation == 3
        assert restored.sent[-1] == first.sent[-1]
    finally:
        await session.close()
