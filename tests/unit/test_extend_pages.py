# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Numbered native queries have one complete reply, distinct from transfer fragments."""

import asyncio
from typing import Any

import pytest
import pytest_asyncio

import coherence
from coherence import _extend_operations as op
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence.comparator import InverseComparator, SafeComparator
from coherence.extractor import Extractors
from coherence.filter import Filters, _PageFilter
from coherence.serialization import PofSerializer
from tests.unit.test_extend import Peer, ensure_reply, public_cache
from tests.unit.test_extend_listeners import managed, ready_peer
from tests.unit.test_extend_operations import page

# Captured from the pass-through Java proxy. The member list is an Object[],
# not the Binary continuation sent by an ordinary fragmented query.
COOKIE = bytes.fromhex("57035701410141034103")
END = bytes.fromhex("57036441404140")
NULL = op.ints(_pof._NULL)
LIMIT = bytes.fromhex("8e0100003d004001410303640464056440")
ORDERED = bytes.fromhex("8e0100003d0040014103026a032b0000640161400464056440")


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = ready_peer()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    return stub


def reply(sequence: int, *keys: str, limit: bytes = LIMIT, cookie: bytes = COOKIE, keys_only: bool = False) -> bytes:
    rows = page(sequence, *keys, keys_only=keys_only)
    assert rows.endswith(op.ints(7, _pof._NULL, 8, _pof._NULL, -1))
    return rows[:-5] + op.ints(7) + limit + op.ints(8) + cookie + op.ints(-1)


def ordered(sequence: int, values: list[Any], limit: bytes = ORDERED) -> bytes:
    data = op.ints(7, 1000, 10, 0, _pof._INT64, sequence, 2, -44, 5, _pof._MAP, len(values))
    for index, value in enumerate(values):
        data += op.binary(_pof.encode(str(index))) + op.binary(_pof.encode(value))
    return data + op.ints(7) + limit + op.ints(8, _pof._NULL, -1)


@pytest.mark.asyncio
async def test_filter_cookie_and_key_collection_on_every_request(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.key_pager(3)
        with pytest.raises(ValueError):
            await pager.previous()
        for request, number, sent, incoming in (
            (5, 0, NULL, COOKIE),
            (6, 1, COOKIE, END),
            (7, 2, END, END),
            (8, 1, END, END),
            (9, 0, NULL, COOKIE),
        ):
            limit = _PageFilter(Filters.always(), 3, number, None)
            control = PofSerializer().serialize_control(limit, query=True)
            keys = ["a", "b", "c"] if not number else []
            peer.feed(reply(request, *keys, limit=control[1:], cookie=incoming, keys_only=True))
            if request in (5, 6):
                assert await pager.next() == keys
            elif request == 8:
                assert await pager.previous() == keys
            else:
                assert await pager.page(number) == keys
            assert peer.sent[-1].endswith(op.ints(2, _pof._TRUE, 4) + sent + op.ints(-1))
            if request == 6:
                assert await pager.next() == [] and len(peer.sent) == 6
        await pager.aclose()
        await pager.aclose()
        with pytest.raises(RuntimeError, match="closed"):
            await pager.next()
        assert len(peer.sent) == 9


@pytest.mark.asyncio
async def test_frozen_predicate_and_order(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        predicate: Any = Filters.equals(Extractors.identity(), "original")
        comparator = SafeComparator()
        pager = cache.value_pager(1, predicate, comparator)
        frame = PofSerializer().serialize_control(_PageFilter(predicate, 1, 0, comparator), query=True)
        predicate.value = "changed"
        comparator.nullFirst = False
        peer.feed(ordered(5, ["original"], frame[1:]))
        assert await pager.next() == ["original"]
        assert b"original" in peer.sent[-1] and b"changed" not in peer.sent[-1]
        assert peer.sent[-1].endswith(
            op.ints(3, 43, 0, 0, _pof._NULL, 1, _pof._TRUE, -1, 4, _pof._NULL, 5, _pof._NULL, -1, 4, _pof._NULL, -1)
        )


@pytest.mark.asyncio
async def test_stable_sort_page_then_project(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.entry_pager(3, comparator=SafeComparator())
        # One candidate per member can remain even after the requested end.
        peer.feed(ordered(5, [None]))
        assert await pager.page(1) == []
        # Java String.compareTo compares UTF-16 units. Preserve all equal ranks
        # in encounter order, even across a cut in the middle of a tie.
        peer.feed(ordered(6, ["\ue000", "𐀀", None, "a", "a", "a", "z"]))
        result = await pager.page(1)
        assert [(row.key, row.value) for row in result] == [("5", "a"), ("6", "z"), ("1", "𐀀")]


@pytest.mark.asyncio
async def test_decode_failure_does_not_commit_page(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.value_pager(3)
        peer.feed(reply(5, "a", "b", "c"))
        assert await pager.next() == [None] * 3
        limit = LIMIT.replace(b"\x03\x64", b"\x02\x6a\x03\x64")
        peer.feed(reply(6, "d", limit=limit, cookie=END))
        with monkeypatch.context() as patch:

            def fail(*_: Any) -> Any:
                raise ValueError("application decoder")

            patch.setattr(PofSerializer, "deserialize", fail)
            with pytest.raises(ValueError, match="application decoder"):
                await pager.next()
        peer.feed(reply(7, "d", limit=limit, cookie=END))
        assert await pager.next() == [None]
        assert all(data.endswith(op.ints(4) + COOKIE + op.ints(-1)) for data in peer.sent[5:])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        page(5, "a", cookie=b"ordinary"),
        reply(5, "a", cookie=op.binary(b"not-members")),
        reply(5, "a", cookie=op.ints(_pof._COLLECTION, 0)),
        reply(5, "a", cookie=END[:-1] + b"\x00"),
        reply(5, "a", cookie=COOKIE.replace(b"\x57\x01\x41\x01", b"\x57\x02\x41\x01\x41\x01")),
        reply(5, "a", cookie=COOKIE.replace(b"\x41\x01", b"\x41\x00")),
        reply(5, "a", cookie=COOKIE[:-1] + b"\x02"),
        reply(5, "a", limit=LIMIT.replace(b"\x04\x64", b"\x04\x41\x03")),
        reply(5, "a", limit=LIMIT.replace(b"\x05\x64", b"\x05\x41\x03")),
        reply(5, "a", limit=LIMIT.replace(b"\x41\x03", b"\x41\x04")),
        reply(5, "a", limit=LIMIT.replace(b"\x41\x03", b"\x42\x03")),
        reply(5, "a", limit=LIMIT.replace(b"\x03\x64", b"\x02\x6a\x03\x64")),
        reply(5, "a", limit=LIMIT.replace(b"\x3d", b"\x3e")),
        reply(5, "a", limit=ORDERED.replace(b"\x02\x6a", b"")),
        reply(5, "a", "a"),
        reply(5, "a", "b", "c", "d"),
        reply(5, "a")[:-1],
        reply(5, "a") + b"\x00",
    ],
)
async def test_validate_complete_reply_before_projection(
    peer: Peer, bad: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):

        def forbidden(*_: Any) -> Any:
            pytest.fail("reader before validation")

        monkeypatch.setattr(PofSerializer, "deserialize_key", forbidden)
        peer.feed(bad)
        with pytest.raises(ValueError):
            await cache.entry_pager(3).next()
        assert peer.closed and len(peer.sent) == 5


@pytest.mark.asyncio
async def test_limits_and_unsupported_orders(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        for invalid in (0, True, -1, op._MAX_ROWS + 1):
            with pytest.raises(ValueError):
                cache.entry_pager(invalid)
        for order in (SafeComparator(null_first=False), SafeComparator("score"), InverseComparator("score")):
            with pytest.raises(coherence.OperationNotSupportedError):
                cache.value_pager(2, comparator=order)
        with pytest.raises(ValueError):
            await cache.value_pager(2, comparator=SafeComparator()).page(op._MAX_ROWS // 2)
        with pytest.raises(ValueError):
            cache.key_pager(1, Filters.for_keys(Filters.always(), ["a"]))
        assert len(peer.sent) == 4
        monkeypatch.setattr(op, "_MAX_COOKIE", len(COOKIE) - 1)
        peer.feed(reply(5, "a"))
        with pytest.raises(wire.ProtocolError, match="Oversized"):
            await cache.entry_pager(3).next()
        assert peer.closed


@pytest.mark.asyncio
async def test_no_order_guess_for_incompatible_values(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.value_pager(3, comparator=SafeComparator())
        for seq, values in enumerate(([pof.Int32(3), pof.Int64(4)], [pof.Float64(1.0)]), 5):
            peer.feed(ordered(seq, values))
            with pytest.raises(TypeError):
                await pager.page(1)
            with pytest.raises(ValueError):
                await pager.previous()
        assert not peer.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_busy_close_and_cancel(peer: Peer, cancel: bool) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.entry_pager(3)
        task = asyncio.create_task(pager.next())
        await peer.wrote.wait()
        with pytest.raises(RuntimeError, match="active"):
            await pager.next()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert peer.closed
        else:
            await pager.aclose()
            peer.feed(reply(5, "a"))
            with pytest.raises(RuntimeError, match="closed"):
                await task
            assert not peer.closed
        assert len(peer.sent) == 5


@pytest.mark.asyncio
async def test_deadline_during_decode_discards_cookie(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.value_pager(3)
        peer.feed(reply(5, "a", "b", "c"))
        loop = asyncio.get_running_loop()
        with monkeypatch.context() as patch:

            read_key = PofSerializer.deserialize_key
            expired = loop.time() + 60

            def expire(codec: PofSerializer, frame: bytes) -> Any:
                patch.setattr(loop, "time", lambda: expired)
                return read_key(codec, frame)

            patch.setattr(PofSerializer, "deserialize_key", expire)
            with pytest.raises(TimeoutError):
                await pager.next()
        peer.feed(reply(6, cookie=END))
        assert await pager.next() == []
        assert peer.sent[-1].endswith(op.ints(4, _pof._NULL, -1))


@pytest.mark.asyncio
async def test_local_truncate_ack_and_stale_handle(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.value_pager(3)
        peer.feed(reply(5, "a", "b", "c"))
        assert await pager.next() == [None] * 3
        peer.reply(7, 10, 6, None)
        await cache.truncate()
        with pytest.raises(ConnectionError, match="truncate"):
            await pager.next()
        assert len(peer.sent) == 6
        peer.feed(reply(7, "a", "b", "c"))
        assert await pager.page(0) == [None] * 3
        await cache.release()
        ensure_reply(peer, 8, 7)
        assert await session.get_cache("test") is not cache
        size = len(peer.sent)
        with pytest.raises(RuntimeError, match="released"):
            await pager.next()
        assert len(peer.sent) == size


@pytest.mark.asyncio
async def test_binary_transfer_batched_once(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        peer.feed(page(5, "a", cookie=b"next", keys_only=True))
        peer.feed(page(6, "b", "c", keys_only=True))
        batches = await cache.key_pages(2)
        assert await anext(batches) == ["a", "b"]
        assert peer.sent[-1].endswith(op.ints(2, _pof._TRUE, 3) + op.binary(b"next") + op.ints(-1))
        assert await anext(batches) == ["c"]
        await batches.aclose()
        assert len(peer.sent) == 6


@pytest.mark.asyncio
async def test_lost_channel_discards_partial_batch(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        peer.feed(page(5, "a", cookie=b"next"))
        batches = await cache.entry_pages(2)
        peer.reader.feed_eof()
        with pytest.raises(ConnectionError):
            await anext(batches)
        assert [batch async for batch in batches] == []


@pytest.mark.asyncio
async def test_truncate_during_page(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        pager = cache.value_pager(3)
        peer.feed(op.ints(7, 13, 10, 0, _pof._INT32, 0, 2, _pof._NULL, 3, _pof._NULL, 4, _pof._NULL, 7, _pof._TRUE, -1))
        peer.feed(reply(5, "a", "b", "c"))
        with pytest.raises(ConnectionError, match="truncate"):
            await pager.next()
        peer.feed(reply(6, cookie=END))
        assert await pager.next() == []
        assert peer.sent[-1].endswith(op.ints(4, _pof._NULL, -1))
