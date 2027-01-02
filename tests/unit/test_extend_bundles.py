# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise public bundlers at the native session queue and socket boundaries."""

import asyncio
from typing import Any

import pytest
import pytest_asyncio

import coherence
from coherence import _extend_operations as op
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence.serialization import PofSerializer
from tests.unit.test_extend import CONNECTED, DOWNGRADED, Peer, ensure_reply, public_cache

pytestmark = pytest.mark.asyncio
CONFIRM = pof.ObjectArray((True, None))


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = Peer()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    stub.feed(DOWNGRADED)
    stub.reply(0, 4, 2, pof.Int32(2), kind=12)
    return stub


def rows(peer: Peer, request: int, *pairs: tuple[Any, Any], version: int = 10) -> None:
    body = op.ints(7, 0, version, 0, _pof._INT64, request, 3, _pof._MAP, len(pairs))
    for key, value in pairs:
        body += op.binary(_pof.encode(key)) + op.binary(_pof.encode(value))
    peer.feed(body + op.ints(-1))


async def test_native_get_all(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    narrow, wide = pof.Int32(42), pof.Int64(42)
    async with cache.read_bundler(max_size=4, delay_millis=1000) as reader:
        rows(peer, 5, (wide, ["wide"]), (narrow, None))
        result = await asyncio.gather(*(reader.get(key) for key in (narrow, wide, wide, "missing")))
        assert result[0] == coherence.ReadResult(True, None)
        assert result[1] == result[2] == coherence.ReadResult(True, ["wide"])
        assert result[1].value is not result[2].value
        assert result[3] == coherence.ReadResult(False, None)
        batch = op.keys(PofSerializer(), (narrow, wide, "missing"))
        assert peer.sent[-1] == op.Request(wire.GET_ALL, op.selection(batch), op.ack).packet(7, 10, 5)
    async with cache.encoded().read_bundler(max_size=1, delay_millis=1) as raw:
        rows(peer, 6, ("a", None))
        assert await raw.get("a") == coherence.ReadResult(True, pof.PofFrame(_pof.encode(None)))
    await session.close()


async def test_native_put_all(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with cache.write_bundler(max_size=2, delay_millis=1000) as writer:
        peer.reply(7, 10, 5, None)
        assert await asyncio.gather(writer.put("a", None), writer.put("b", "v")) == [None, None]
        expected = op.put_all(PofSerializer(), {"a": None, "b": "v"}, 0)
        assert expected and peer.sent[-1] == expected.packet(7, 10, 5)
    await session.close()


@pytest.mark.parametrize("operation", ["get", "put", "remove"])
async def test_no_grpc_metadata(peer: Peer, operation: str) -> None:
    session, cache = await public_cache(peer)
    async with (
        cache.read_bundler(max_size=1, delay_millis=1) as reads,
        cache.write_bundler(max_size=1, delay_millis=1) as writes,
    ):
        call = getattr(reads if operation == "get" else writes, operation)
        args = ("k", "value") if operation == "put" else ("k",)
        for headers in ((), (("test", "value"),)):
            with pytest.raises(ValueError, match="metadata"):
                await call(*args, metadata=headers)
        assert not peer.wrote.is_set() and not reads.closed and not writes.closed
    await session.close()


async def test_order_and_expiry_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = Peer()
    monkeypatch.setattr(asyncio, "open_connection", peer.connect)
    peer.feed(CONNECTED)
    peer.reply(0, 4, 2, pof.Int32(2), kind=12)
    session, cache = await public_cache(peer)
    async with cache.write_bundler(max_size=8, delay_millis=20) as writer:
        for ttl in [True, 0.5, -2, 2**31]:
            with pytest.raises(ValueError, match="TTL"):
                await writer.put("bad", None, ttl)  # type: ignore[arg-type]
        peer.reply(7, 11, 5, None)
        peer.reply(7, 11, 6, None)
        rows(peer, 7, version=11)
        rows(peer, 8, version=11)
        rows(peer, 9, ("key", CONFIRM), ("absent", CONFIRM), version=11)
        peer.reply(7, 11, 10, None)
        calls = [
            writer.put("key", "first"),
            writer.put("other", None),
            writer.put("key", "last"),
            writer.put("ttl", None, 900),
            writer.put("never", "v", -1),
            writer.remove("key"),
            writer.remove("absent"),
            writer.put("final", None),
        ]
        assert await asyncio.gather(*calls) == [None] * len(calls)
        for request, entries, ttl in [
            (5, {"key": "first", "other": None}, 0),
            (6, {"key": "last"}, 0),
            (7, {"ttl": None}, 900),
            (8, {"never": "v"}, -1),
            (10, {"final": None}, 0),
        ]:
            expected = op.put_all(PofSerializer(), entries, ttl)
            assert expected and expected.packet(7, 11, request) == peer.sent[request - 1]
        assert op.selection(op.keys(PofSerializer(), ["key", "absent"])) in peer.sent[8]
    await session.close()


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("expire", [False, True])
async def test_departure_behind_session_queue(peer: Peer, write: bool, expire: bool) -> None:
    session, cache = await public_cache(peer)
    worker: Any = (cache.write_bundler if write else cache.read_bundler)(max_size=2, delay_millis=1000)
    async with asyncio.timeout(3), worker:
        async with session._lock:  # type: ignore[attr-defined]
            end = asyncio.get_running_loop().time() + (0.1 if expire else 2)
            gone = asyncio.create_task(
                worker.put("gone", "drop", deadline=end) if write else worker.get("gone", deadline=end)
            )
            value = ["saved"]
            keep = asyncio.create_task(worker.put("keep", value) if write else worker.get("keep"))
            while not getattr(session, "_pending"):
                await asyncio.sleep(0)
            value[0] = "changed"
            if not expire:
                gone.cancel()
            with pytest.raises(TimeoutError if expire else asyncio.CancelledError) as before:
                await gone
            assert not isinstance(before.value.__cause__, coherence.WriteOutcomeUnknown)
            assert not peer.wrote.is_set()
        await peer.wrote.wait()
        assert b"gone" not in peer.sent[-1] and b"keep" in peer.sent[-1]
        if write:
            assert b"saved" in peer.sent[-1] and b"changed" not in peer.sent[-1]
            peer.reply(7, 10, 5, None)
            assert await keep is None
        else:
            rows(peer, 5, ("keep", "stored"))
            assert await keep == coherence.ReadResult(True, "stored")
        assert len(peer.sent) == 5
    await session.close()


@pytest.mark.parametrize("write", [False, True])
async def test_departure_after_dispatch_keeps_siblings(peer: Peer, write: bool) -> None:
    session, cache = await public_cache(peer)
    worker: Any = (cache.write_bundler if write else cache.read_bundler)(max_size=2, delay_millis=1000)
    async with asyncio.timeout(3), worker:
        first, second = [asyncio.create_task(worker.put(k, None) if write else worker.get(k)) for k in ("one", "two")]
        await peer.wrote.wait()
        assert b"one" in peer.sent[-1] and b"two" in peer.sent[-1]
        first.cancel()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await first
        assert isinstance(cancelled.value.__cause__, coherence.WriteOutcomeUnknown) == write
        assert not peer.closed and not second.done()
        if write:
            peer.reply(7, 10, 5, None)
            assert await second is None
        else:
            rows(peer, 5, ("one", None), ("two", "ok"))
            assert await second == coherence.ReadResult(True, "ok")
        assert not worker.closed and len(peer.sent) == 5
    await session.close()


@pytest.mark.parametrize("second", ["one", "foreign"])
async def test_bad_batch_rejects_all_before_app_decoder(
    peer: Peer, second: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, cache = await public_cache(peer)
    monkeypatch.setattr(PofSerializer, "deserialize", lambda *args: pytest.fail("premature decoder"))
    rows(peer, 5, ("one", None), (second, "invalid"))
    async with cache.read_bundler(max_size=2, delay_millis=1000) as reader:
        results = await asyncio.gather(reader.get("one"), reader.get("two"), return_exceptions=True)
        assert all(isinstance(err, ValueError) and "Unexpected or duplicate" in str(err) for err in results)
        assert peer.closed and len(peer.sent) == 5
    await session.close()


@pytest.mark.parametrize(
    "second",
    [
        None,
        ("b", [True, None]),
        ("b", pof.ObjectArray((False, None))),
        ("b", pof.ObjectArray((True, "wrong"))),
        ("a", CONFIRM),
        ("c", CONFIRM),
    ],
)
async def test_partial_or_invalid_remove_stops_worker(peer: Peer, second: tuple[str, Any] | None) -> None:
    session, cache = await public_cache(peer)
    async with asyncio.timeout(3), cache.write_bundler(max_size=2, delay_millis=1000) as writer:
        first = asyncio.create_task(writer.remove("a"))
        other = asyncio.create_task(writer.remove("b"))
        await peer.wrote.wait()
        later = asyncio.create_task(writer.put("a", "do not send"))
        rows(peer, 5, ("a", CONFIRM), *(() if second is None else (second,)))
        for task in (first, other):
            with pytest.raises(coherence.WriteOutcomeUnknown) as err:
                await task
            assert err.value.__cause__ is not None
        with pytest.raises(RuntimeError, match="closed"):
            await later
        assert writer.closed and peer.closed and len(peer.sent) == 5
    await session.close()


@pytest.mark.parametrize("action", ["session", "release", "worker", "eof"])
async def test_inflight_retirement(peer: Peer, action: str) -> None:
    session, cache = await public_cache(peer)
    async with asyncio.timeout(3), cache.write_bundler(max_size=2, delay_millis=1000) as writer:
        tasks = [asyncio.create_task(writer.put(k, None)) for k in ("one", "two")]
        await peer.wrote.wait()
        if action == "eof":
            peer.reader.feed_eof()
        elif action == "session":
            await session.close()
        elif action == "release":
            await cache.release()
        else:
            await writer.close()
        for task in tasks:
            with pytest.raises(coherence.WriteOutcomeUnknown):
                await task
        assert writer.closed and len(peer.sent) == 5
    assert peer.closed
    await session.close()


@pytest.mark.parametrize("action", ["session", "release"])
async def test_retire_collecting_workers(peer: Peer, action: str) -> None:
    session, cache = await public_cache(peer)
    async with (
        cache.encoded().read_bundler(max_size=3, delay_millis=1000) as reads,
        cache.write_bundler(max_size=3, delay_millis=1000) as writes,
    ):
        read = asyncio.create_task(reads.get("ignored"))
        write = asyncio.create_task(writes.put("ignored", "v"))
        await asyncio.sleep(0)
        if action == "session":
            await session.close()
        else:
            await cache.release()
        for pending in (read, write):
            with pytest.raises(RuntimeError, match="closed"):
                await pending
        assert reads.closed and writes.closed
        assert not any(b"ignored" in packet for packet in peer.sent)
    await session.close()


async def test_rebind_checks_expiry_on_actual_channel(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    async with cache.write_bundler(max_size=1, delay_millis=1) as writer:
        for version in (10, 11, 10):
            if version != 10 or peer.closed:
                peer = Peer()
                monkeypatch.setattr(asyncio, "open_connection", peer.connect)
                peer.feed(CONNECTED if version == 11 else DOWNGRADED)
                peer.reply(0, 4, 2, pof.Int32(2), kind=12)
                ensure_reply(peer)
            if version == 10:
                with pytest.raises(coherence.OperationNotSupportedError, match="PutAllWithExpiry"):
                    await writer.put("timed", "skip", ttl=-1)
                assert len(peer.sent) == 4
                peer.reply(7, 10, 5, None)
                await writer.put("normal", "ok", ttl=0)
            else:
                rows(peer, 5, version=11)
                await writer.put("timed", "ok", ttl=-1)
            assert not writer.closed and len(peer.sent) == 5
            peer.reader.feed_eof()
            with pytest.raises(ConnectionError):
                await cache.size()
            assert peer.closed
    await session.close()


async def test_recheck_listener_before_encoded_dispatch(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    raw = pof.PofFrame(_pof.encode("raw"))
    async with asyncio.timeout(3), cache.encoded().write_bundler(max_size=1, delay_millis=1) as writer:
        async with session._lock:  # type: ignore[attr-defined]
            rejected = asyncio.create_task(writer.put("k", raw))
            while not getattr(session, "_pending"):
                await asyncio.sleep(0)
            with_listener = getattr(cache, "_events_manager")
            monkeypatch.setattr(with_listener, "_has_full_listener", lambda: True)
        with pytest.raises(coherence.OperationNotSupportedError, match="full listeners"):
            await rejected
        assert not peer.wrote.is_set() and not writer.closed
        monkeypatch.setattr(with_listener, "_has_full_listener", lambda: False)
        peer.reply(7, 10, 5, None)
        await writer.put("k", raw)
        assert op.binary(raw.data) in peer.sent[-1]
    await session.close()


async def test_all_depart_before_write_reuses_worker(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with asyncio.timeout(3), cache.write_bundler(max_size=1, delay_millis=1000) as writer:
        async with session._lock:  # type: ignore[attr-defined]
            gone = asyncio.create_task(writer.remove("gone"))
            while not getattr(session, "_pending"):
                await asyncio.sleep(0)
            gone.cancel()
            with pytest.raises(asyncio.CancelledError):
                await gone
            while getattr(session, "_pending"):
                await asyncio.sleep(0)
        assert not peer.wrote.is_set()
        peer.reply(7, 10, 5, None)
        await writer.put("new", "ok")
        assert not writer.closed and len(peer.sent) == 5 and b"new" in peer.sent[-1]
    await session.close()


async def test_oversized_batch_fails_before_dispatch(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    async with cache.write_bundler(max_size=2, delay_millis=5) as writer:
        with monkeypatch.context() as patch:
            patch.setattr(wire, "_MAX_FRAME", 128)
            results = await asyncio.gather(writer.put("a", "a" * 80), writer.put("b", "b" * 80), return_exceptions=True)
            assert all(isinstance(result, _pof.LimitError) for result in results)
        assert not peer.wrote.is_set() and not writer.closed
        peer.reply(7, 10, 5, None)
        await writer.put("a", None)
    await session.close()


async def test_contradictory_key_associations_are_not_coalesced(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.extend_peer import Associated, old_model
    from tests.unit.test_extend import extend_options

    session = await coherence.Session.create(extend_options(pof_context=old_model()))
    ensure_reply(peer)
    cache: coherence.NamedCache[Associated, Any] = await session.get_cache("associated")
    routes = iter(("east", "west"))
    monkeypatch.setattr(Associated, "get_associated_key", lambda self: next(routes))
    async with cache.encoded().read_bundler(max_size=2, delay_millis=1000) as reader:
        key = Associated("same", 10)
        answers = await asyncio.gather(reader.get(key), reader.get(key), return_exceptions=True)
        assert all(isinstance(e, ValueError) and "routes" in str(e) for e in answers)
        assert len(peer.sent) == 4
    await session.close()
