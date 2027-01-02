# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native cache requests, validation, continuation ownership and partial outcomes."""

import asyncio
from typing import Any

import pytest
import pytest_asyncio

import coherence
from coherence import _extend_operations as op
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence.aggregator import Aggregators
from coherence.filter import Filters, MapEventFilter, _PageFilter
from coherence.processor import Processors
from coherence.serialization import PofSerializer
from tests.unit.test_extend import DOWNGRADED, Peer, ensure_reply, public_cache
from tests.unit.test_extend_listeners import managed, update


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = Peer()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    stub.feed(DOWNGRADED)
    stub.reply(0, 4, 2, pof.Int32(2), kind=12)
    return stub


def page(request: int, *keys: str, cookie: bytes | None = None, invoke: bool = False, keys_only: bool = False) -> bytes:
    header = op.ints(7, 1000, 10, 0, _pof._INT64, request)
    fmt = op.ints(2, -43, 4) if keys_only else op.ints(2, -44, 5)
    if invoke:
        fmt = op.ints(3)
    body = op.ints(_pof._COLLECTION if keys_only else _pof._MAP, len(keys))
    for key in keys:
        body += op.binary(_pof.encode(key))
        if not keys_only:
            body += op.binary(_pof.encode(None))
    state = b"" if cookie is None else op.ints(6) + op.binary(cookie)
    return header + fmt + body + state + op.ints(7, _pof._NULL, 8, _pof._NULL, -1)


@pytest.mark.asyncio
async def test_explicit_empty_and_invalid_controls_never_dispatch(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    proc = Processors.conditional_put(Filters.always(), None)
    assert [v async for v in await cache.get_all(set())] == []
    await cache.put_all({})
    assert [v async for v in await cache.invoke_all(proc, keys=())] == []
    assert [v async for v in await cache.values(Filters.for_keys(Filters.always(), []))] == []
    assert [v async for v in await cache.keys(Filters.for_keys(Filters.always(), []))] == []
    with pytest.raises(ValueError, match="Duplicate"):
        await cache.invoke_all(proc, keys=("a", "a"))
    with pytest.raises(ValueError, match="mutually"):
        await cache.aggregate(Aggregators.count(), keys=set(), filter=Filters.always())
    with pytest.raises(ValueError, match="Event"):
        await cache.invoke_all(proc, filter=Filters.event(Filters.always()))
    with pytest.raises(coherence.OperationNotSupportedError):
        await cache.entries(_PageFilter(Filters.always(), 10, 1, None))
    with pytest.raises(coherence.OperationNotSupportedError):
        await cache.values(comparator=object())
    with pytest.raises(TypeError):
        await cache.add_index(None)
    with pytest.raises(TypeError):
        await cache.invoke_all(None, keys=())
    for invalid in (-2, 2147483648, True, 1.25):
        with pytest.raises(ValueError, match="milliseconds"):
            await cache.put_all({}, ttl=invalid)
    assert not peer.wrote.is_set()
    await session.close()


def test_freeze_bulk_targets_before_any_values(monkeypatch: pytest.MonkeyPatch) -> None:
    codec = PofSerializer()
    entries = {"first": "one", "second": "two"}
    serialize = codec.serialize

    def edit(value: Any) -> bytes:
        if value == "one":
            entries.clear()
            entries["changed"] = "bad"
        return serialize(value)

    expected = op.put_all(codec, entries, 0)
    monkeypatch.setattr(codec, "serialize", edit)
    actual = op.put_all(codec, entries, 0)
    assert expected and actual and expected.fields == actual.fields
    assert entries == {"changed": "bad"}


@pytest.mark.asyncio
async def test_frozen_frames_in_queue(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.draining.clear()
    values = {"queued": "initial"}
    peer.reply(7, 10, 5, pof.Int32(0))
    peer.reply(7, 10, 6, None)
    async with asyncio.timeout(2):
        first = asyncio.create_task(cache.size())
        await peer.wrote.wait()
        second = asyncio.create_task(cache.put_all(values))
        await asyncio.sleep(0)
        values["queued"] = "changed"
        peer.draining.set()
        assert await first == 0
        await second
    assert b"initial" in peer.sent[-1] and b"changed" not in peer.sent[-1]
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [("b",), ("a", "a")])
async def test_check_membership_before_value_projection(peer: Peer, bad: tuple[str, ...]) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, *bad))
    with pytest.raises(ValueError, match="Unexpected or duplicate"):
        await cache.values(Filters.for_keys(Filters.always(), ["a"]))
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invoke", [True, False])
async def test_foreign_key_in_bulk_reply(peer: Peer, invoke: bool) -> None:
    session, cache = await public_cache(peer)
    peer.reply(7, 10, 5, {pof.Binary(_pof.encode("other")): pof.Binary(_pof.encode("v"))})
    if invoke:
        with pytest.raises(coherence.WriteOutcomeUnknown):
            await cache.invoke_all(Processors.extract(), keys={"a"})
    else:
        with pytest.raises(ValueError, match="Unexpected"):
            await cache.get_all({"a"})
    assert peer.closed and len(peer.sent) == 5
    await session.close()


@pytest.mark.asyncio
async def test_continuation_pauses_without_owning_transport(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next"))
    results = await cache.entries()
    assert (await anext(results)).key == "a"
    peer.reply(7, 10, 6, pof.Int32(2))
    assert await cache.size() == 2
    peer.feed(page(7, cookie=b"empty"))
    peer.feed(page(8, "b"))
    assert [(row.key, row.value) async for row in results] == [("b", None)]
    assert b"next" in peer.sent[-2] and b"empty" in peer.sent[-1]
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("view", [False, True])
@pytest.mark.parametrize("restricted", [False, True])
async def test_key_selection_on_every_fragment(peer: Peer, view: bool, restricted: bool) -> None:
    session, cache = await public_cache(peer)
    selector = Filters.for_keys(Filters.always(), ["a", "b"]) if restricted else Filters.always()
    peer.feed(page(5, "a", cookie=b"next", keys_only=not restricted))
    peer.feed(page(6, cookie=b"last", keys_only=not restricted))
    peer.feed(page(7, "b", keys_only=not restricted))
    if view:
        assert [k async for k in await cache._view_key_frames(selector)] == [_pof.encode("a"), _pof.encode("b")]
    else:
        assert [k async for k in await cache.keys(selector, by_page=True)] == ["a", "b"]
    assert len(peer.sent) == 7
    for packet, cookie in zip(peer.sent[4:], (None, b"next", b"last")):
        suffix = b"" if restricted else op.ints(2, _pof._TRUE)
        assert op.inline(cache._serializer.serialize_control(selector, query=True)) in packet
        if cookie is not None:
            suffix += op.ints(3) + op.binary(cookie)
        assert packet.endswith(suffix + op.ints(-1))
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [("a", "a"), ("a", "other")])
async def test_key_membership_checked_before_delivery(peer: Peer, bad: tuple[str, ...]) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, *bad))
    with pytest.raises(ValueError, match="Unexpected or duplicate"):
        await cache.keys(Filters.for_keys(Filters.always(), ["a"]))
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_key_collection_rejects_decorated_duplicate(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    key = _pof.encode("a")
    header = op.ints(7, 1000, 10, 0, _pof._INT64, 5, 2, -43, 4, _pof._COLLECTION, 2)
    peer.feed(header + op.Key.decorated(key, key).binary + op.binary(key) + op.ints(7, _pof._NULL, 8, _pof._NULL, -1))
    with pytest.raises(ValueError, match="Duplicate"):
        await cache.keys()
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        op.ints(_pof._MAP, 0),
        op.ints(_pof._COLLECTION, -1),
        op.ints(_pof._COLLECTION, 1) + op.binary(_pof.encode(None)),
        op.ints(_pof._COLLECTION, 1) + _pof.encode_raw("not Binary"),
        op.ints(_pof._COLLECTION, 1) + op.binary(_pof.encode("a")) + op.binary(_pof.encode("unexpected")),
    ],
)
async def test_malformed_key_payload(peer: Peer, payload: bytes) -> None:
    session, cache = await public_cache(peer)
    header = op.ints(7, 1000, 10, 0, _pof._INT64, 5, 2, -43, 4)
    peer.feed(header + payload + op.ints(7, _pof._NULL, 8, _pof._NULL, -1))
    with pytest.raises(wire.ProtocolError):
        await cache.keys()
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_key_collection_is_not_an_entry_result(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", keys_only=True))
    with pytest.raises(wire.ProtocolError):
        await cache.entries()
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_cancel_key_transfer_discards_the_channel(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", keys_only=True))
    rows = await cache.keys()
    assert await anext(rows) == "a"
    peer.wrote.clear()
    async with asyncio.timeout(2):
        pending = asyncio.create_task(rows.__anext__())
        await peer.wrote.wait()
        await rows.aclose()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await pending
        assert not isinstance(cancelled.value.__cause__, coherence.WriteOutcomeUnknown)
    assert peer.closed and len(peer.sent) == 6
    await session.close()


@pytest.mark.asyncio
async def test_key_view_subscribes_before_scan_and_repairs_on_same_channel(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    codec = PofSerializer()

    async def packet(request: int) -> bytes:
        await peer.wrote.wait()
        peer.wrote.clear()
        assert len(peer.sent) == request
        return peer.sent[-1]

    async with managed(session):
        opening = asyncio.create_task(cache.key_view(Filters.always()))
        for request, mask in ((5, 0x14), (6, 0x09)):
            subscription = await packet(request)
            assert op.ints(7, 12, 10, 0, _pof._INT64, request) in subscription
            assert op.inline(codec.serialize_control(MapEventFilter.from_mask(mask))) in subscription
            assert subscription.endswith(op.ints(3, _pof._TRUE, 4, _pof._TRUE, -1))
            peer.reply(7, 10, request, None)
        scan = await packet(7)
        assert scan.endswith(op.ints(2, _pof._TRUE, -1))
        # A matching key leaves during the scan. Do not publish the stale row.
        remove_id = next(iter(cache._events_manager._filter_id_listener_group_map))
        peer.feed(update(remove_id, key="gone"))
        peer.feed(page(7, "a", "gone", keys_only=True))
        repair = await packet(8)
        assert not opening.done()
        selector = Filters.for_keys(Filters.always(), ["gone"])
        assert op.inline(codec.serialize_control(selector, query=True)) in repair
        assert repair.endswith(op.inline(codec.serialize_control(selector, query=True)) + op.ints(-1))
        peer.feed(page(8))
        view = await opening
        assert await view.snapshot() == ("a",)
        closing = asyncio.create_task(view.close())
        for request in (9, 10):
            await packet(request)
            peer.reply(7, 10, request, None)
        await closing


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [True, False])
async def test_buffered_key_does_not_outlive_its_channel(peer: Peer, lost: bool) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", "b", keys_only=True))
    rows = await cache.keys()
    assert await anext(rows) == "a"
    if lost:
        peer.reader.feed_eof()
        with pytest.raises((ConnectionError, asyncio.IncompleteReadError)):
            await cache.size()
        with pytest.raises(ConnectionError):
            await anext(rows)
    else:
        await cache.release()
        with pytest.raises(RuntimeError, match="released"):
            await anext(rows)
    assert [k async for k in rows] == []
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_page",
    [
        page(6, "a", keys_only=True),
        page(6, "b", cookie=b"next", keys_only=True),
        page(6, "b", keys_only=True)[:-1],
        page(6, "b"),
    ],
)
async def test_no_malformed_second_page_exposed(peer: Peer, bad_page: bytes) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", keys_only=True))
    peer.feed(bad_page)
    rows = await cache.keys()
    assert await anext(rows) == "a"
    with pytest.raises(ValueError):
        await anext(rows)
    assert [k async for k in rows] == []
    assert peer.closed and len(peer.sent) == 6
    await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["_MAX_ROWS", "_MAX_BYTES", "_MAX_REPLIES", "_MAX_COOKIE"])
async def test_bounded_traversal(peer: Peer, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    session, cache = await public_cache(peer)
    response = page(5, "a", "b", cookie=b"next", keys_only=True)
    monkeypatch.setattr(op, limit, 1)
    peer.feed(response)
    with pytest.raises(wire.ProtocolError):
        await cache.keys()
    assert len(peer.sent) == 5
    await session.close()


@pytest.mark.asyncio
async def test_release_and_reuse_of_numeric_channel(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", keys_only=True))
    results = await cache.keys()
    assert await anext(results) == "a"
    await cache.release()
    ensure_reply(peer, request=6)
    current: coherence.NamedCache[Any, Any] = await session.get_cache("test")
    peer.wrote.clear()
    with pytest.raises(RuntimeError, match="released"):
        await anext(results)
    assert current.active and not peer.wrote.is_set()
    await session.close()


@pytest.mark.asyncio
async def test_deadline_covers_suspended_consumer(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", keys_only=True))
    rows = await cache.keys()
    assert await anext(rows) == "a"
    monkeypatch.setattr(rows, "_deadline", asyncio.get_running_loop().time())
    with pytest.raises(TimeoutError):
        await anext(rows)
    assert len(peer.sent) == 5 and session.is_ready()
    await session.close()


@pytest.mark.asyncio
async def test_late_processor_failure_keeps_prefix_without_replay(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", invoke=True))
    peer.feed(op.ints(7, 1000, 10, 0, _pof._INT64, 6, 1, _pof._TRUE, -1))
    rows = await cache.invoke_all(Processors.conditional_put(Filters.always(), "change"))
    assert (await anext(rows)).key == "a"
    with pytest.raises(coherence.WriteOutcomeUnknown) as failed:
        await anext(rows)
    assert isinstance(failed.value.__cause__, wire.Rejected)
    assert peer.closed and len(peer.sent) == 6
    await session.close()


@pytest.mark.asyncio
async def test_cancel_unconfirmed_invoke_after_first_page(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", invoke=True))
    rows = await cache.invoke_all(Processors.conditional_put(Filters.always(), None))
    assert (await anext(rows)).key == "a"
    peer.wrote.clear()
    async with asyncio.timeout(2):
        task = asyncio.create_task(rows.__anext__())
        await peer.wrote.wait()
        with pytest.raises(RuntimeError, match="Concurrent"):
            await anext(rows)
        await rows.aclose()
        with pytest.raises(asyncio.CancelledError) as interrupted:
            await task
        assert isinstance(interrupted.value.__cause__, coherence.WriteOutcomeUnknown)
    assert peer.closed and len(peer.sent) == 6
    await session.close()


@pytest.mark.asyncio
async def test_cookie_cannot_cross_connection_even_on_same_channel(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next", keys_only=True))
    rows = await cache.keys()
    assert await anext(rows) == "a"
    peer.reader.feed_eof()
    with pytest.raises((ConnectionError, asyncio.IncompleteReadError)):
        await cache.size()

    fresh = Peer()
    monkeypatch.setattr(asyncio, "open_connection", fresh.connect)
    fresh.feed(DOWNGRADED)
    fresh.reply(0, 4, 2, pof.Int32(2), kind=12)
    ensure_reply(fresh)
    fresh.reply(7, 10, 5, pof.Int32(2))
    assert await cache.size() == 2
    assert session.capabilities.extend_generation == 2
    with pytest.raises(ConnectionError, match="lost its connection"):
        await anext(rows)
    assert len(fresh.sent) == 5
    await session.close()


@pytest.mark.asyncio
async def test_encoded_views_share_owner(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    frames = cache.encoded()
    with pytest.raises(TypeError, match="PofFrame"):
        await frames.put("k", b"unframed")
    assert len(peer.sent) == 4
    await cache.release()
    with pytest.raises(RuntimeError, match="released"):
        await frames.get("k")
    await session.close()


def test_single_decoration_preserves_binary_key_contents() -> None:
    codec = PofSerializer()
    payload = pof.Binary(bytes.fromhex("0d011564"))
    frame = codec.serialize_key(payload)
    decorated = op.ints(13, -80) + frame
    assert op.canonical(decorated) == op.canonical(frame) == frame
    for malformed in (op.ints(13, 1) + decorated, bytes.fromhex("1564"), op.ints(13, -(1 << 31)) + frame):
        with pytest.raises(ValueError):
            op.canonical(malformed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        _pof.encode(None),
        op.ints(0x15, 12345, 0, 0, _pof._STRING, 1) + b"x" + op.ints(-1),
        b"\x15",
        _pof.encode("valid") + b"extra",
    ],
)
async def test_restricted_keys_validate_discarded_values_without_app_reader(
    peer: Peer, value: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, cache = await public_cache(peer)
    deserialize = cache._serializer.deserialize

    def unexpected_value_reader(frame: bytes) -> Any:
        if frame == _pof.encode("a"):
            return deserialize(frame)
        raise AssertionError("Keys must not invoke an application value reader")

    monkeypatch.setattr(cache._serializer, "deserialize", unexpected_value_reader)
    payload = op.ints(7, 1000, 10, 0, _pof._INT64, 5, 2, -44, 5, _pof._MAP, 1)
    payload += op.binary(_pof.encode("a")) + op.binary(value)
    peer.feed(payload + op.ints(7, _pof._NULL, 8, _pof._NULL, -1))
    selector = Filters.for_keys(Filters.always(), ["a"])
    try:
        if value == b"\x15" or value.endswith(b"extra"):
            with pytest.raises(ValueError):
                await cache.keys(selector)
            assert peer.closed
        else:
            assert [k async for k in await cache.keys(selector)] == ["a"]
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["a", "foreign"])
async def test_restricted_keys_validate_membership_across_fragments(peer: Peer, second: str) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", cookie=b"next"))
    peer.feed(page(6, second))
    rows = await cache.keys(Filters.for_keys(Filters.always(), ["a", "b"]))
    assert await anext(rows) == "a"
    with pytest.raises(ValueError, match="Unexpected or duplicate"):
        await anext(rows)
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_restricted_keys_count_discarded_value_bytes(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    response = page(5, "a")
    monkeypatch.setattr(op, "_MAX_BYTES", len(response) - 1)
    peer.feed(response)
    with pytest.raises(wire.ProtocolError, match="byte limit"):
        await cache.keys(Filters.for_keys(Filters.always(), ["a"]))
    assert peer.closed
    await session.close()


@pytest.mark.asyncio
async def test_restricted_keys_keep_frozen_selector_across_fragments(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    selector = Filters.for_keys(Filters.always(), ["a", "b"])
    original = op.inline(cache._serializer.serialize_control(selector, query=True))
    peer.feed(page(5, "a", cookie=b"next"))
    peer.feed(page(6, "b"))
    rows = await cache.keys(selector)
    selector.keys[:] = ["foreign"]
    selector.filter = Filters.never()
    assert [key async for key in rows] == ["a", "b"]
    assert all(original in packet for packet in peer.sent[-2:])
    await session.close()


@pytest.mark.asyncio
async def test_restricted_keys_reject_unrequested_collection_shape(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    peer.feed(page(5, "a", keys_only=True))
    with pytest.raises(wire.ProtocolError):
        await cache.keys(Filters.for_keys(Filters.always(), ["a"]))
    assert peer.closed
    await session.close()
