# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Extend notifications on an idle channel, between replies and during failover."""

import asyncio
from contextlib import asynccontextmanager
from typing import Any, Coroutine, TypeVar

import pytest
import pytest_asyncio

from coherence import _extend_notice as notice
from coherence import _extend_operations as op
from coherence import _extend_wire as wire
from coherence import _pof, pof
from coherence.event import MapListener, SessionLifecycleEvent
from coherence.serialization import PofSerializer
from tests.unit.test_extend import DOWNGRADED, Peer, ensure_reply, public_cache

T = TypeVar("T")


@asynccontextmanager
async def managed(session: Any):
    try:
        async with asyncio.timeout(3):
            yield
    finally:
        await session.close()


def ready_peer() -> Peer:
    stub = Peer()
    stub.feed(DOWNGRADED)
    stub.reply(0, 4, 2, pof.Int32(2), kind=12)
    return stub


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Peer:
    stub = ready_peer()
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    return stub


def update(*ids: int, transform: int = 0, key: str = "k", value: str = "new") -> bytes:
    fields = op.ints(7, 13, 10, 0, _pof._INT32, 2)
    if ids:
        fields += op.ints(1, _pof._UNIFORM_ARRAY, _pof._INT64, len(ids)) + b"".join(
            _pof.encode_raw(pof.Int64(i))[1:] for i in ids
        )
    fields += op.ints(2) + op.binary(_pof.encode(key))
    fields += op.ints(3) + op.binary(_pof.encode(value))
    fields += op.ints(4) + op.binary(_pof.encode("old"))
    return fields + op.ints(6, _pof._INT32, transform, -1)


def test_event_shapes() -> None:
    raw = update(0, 33, 0, 1 << 42, transform=2)
    event = notice.event(wire.Response(raw[2:]), 10)
    assert event
    assert event.filter_ids == (33, 1 << 42)
    assert event.transformation_state == 2
    assert not event.synthetic
    assert not event.priming
    assert not event.expired
    delete = op.ints(10, 0, _pof._INT32, 3, 2) + op.Key.freeze(PofSerializer(), "k").binary
    delete += op.ints(5, _pof._TRUE, 9, _pof._TRUE, -1)
    expired = notice.event(wire.Response(delete), 10)
    assert expired
    assert expired.synthetic
    assert expired.expired
    assert expired.key == _pof.encode("k")
    assert not expired.new_value
    assert not expired.old_value
    marker = op.ints(10, 0, _pof._INT32, 0, 2, _pof._NULL, 3, _pof._NULL, 4, _pof._NULL, 7, _pof._TRUE, -1)
    assert notice.event(wire.Response(marker), 10) is None
    for i in range(2, len(raw)):
        with pytest.raises(ValueError):
            notice.event(wire.Response(raw[2:i]), 10)


@pytest.mark.parametrize(
    "body",
    [
        update(-1)[2:],
        update(1, transform=3)[2:],
        update(1)[2:-1] + op.ints(7, _pof._TRUE, -1),
        op.ints(10, 0, _pof._INT32, 1, -1),
        op.ints(10, 0, _pof._INT32, 2, 2, _pof._BINARY, 1, 42, -1),
        op.ints(10, 1, _pof._UNIFORM_ARRAY, _pof._INT32, 1, 1, -1),
        op.ints(10, 7, _pof._TRUE, -1, 0),
        op.ints(10, 10, _pof._TRUE, -1),
    ],
)
def test_bad_notification(body: bytes) -> None:
    with pytest.raises(ValueError):
        notice.event(wire.Response(body), 10)


async def start(stub: Peer, operation: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    stub.wrote.clear()
    task = asyncio.create_task(operation)
    async with asyncio.timeout(2):
        await stub.wrote.wait()
    return task


async def ack(stub: Peer, operation: Coroutine[Any, Any, T], request: int) -> T:
    task = await start(stub, operation)
    stub.reply(7, 10, request, None)
    return await task


@pytest.mark.asyncio
async def test_early_event_and_callback_reentry(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    observed: asyncio.Queue[str] = asyncio.Queue()

    async def receive(event: Any) -> None:
        observed.put_nowait(event.key)
        observed.put_nowait(await cache.get("other"))

    async with managed(session):
        listener = MapListener[Any, Any]().on_any(receive)
        registration = await start(peer, cache.add_map_listener(listener, "k"))
        peer.wrote.clear()
        peer.feed(update())
        assert await observed.get() == "k"
        assert not registration.done()
        peer.reply(7, 10, 5, None)
        await registration
        await peer.wrote.wait()
        peer.reply(7, 10, 6, {pof.Binary(_pof.encode("other")): pof.Binary(_pof.encode("read"))})
        assert await observed.get() == "read"


@pytest.mark.asyncio
async def test_notification_scope_and_deduplication(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    shared: asyncio.Queue[Any] = asyncio.Queue()
    key_only: list[Any] = []
    async with managed(session):
        listener = MapListener[Any, Any]().on_any(shared.put_nowait)
        await ack(peer, cache.add_map_listener(listener, "k"), 5)
        await cache.add_map_listener(MapListener[Any, Any]().on_any(key_only.append), "k")
        await ack(peer, cache.add_map_listener(listener), 6)
        filter_id = next(iter(cache._events_manager._filter_id_listener_group_map))
        peer.feed(update(filter_id, 0, filter_id))
        peer.feed(update(0, filter_id))
        peer.feed(update(filter_id, transform=2, value="projected"))
        assert [(await shared.get()).new for _ in range(3)] == ["new", "new", "projected"]
        assert [event.old for event in key_only] == ["old", "old"]
        await ack(peer, cache.remove_map_listener(listener), 7)
        peer.feed(update(filter_id, key="other"))
        peer.feed(update())
        assert (await shared.get()).key == "k"
        assert shared.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["storage", "malformed", "wrong-channel", "overflow", "late-ack", "eof"])
async def test_gap_fences_callbacks_and_recovery(peer: Peer, failure: str) -> None:
    session, cache = await public_cache(peer)
    gap = asyncio.Event()
    session.on(SessionLifecycleEvent.DISCONNECTED, gap.set)
    blocked = asyncio.Event()

    async def wait_forever(_: Any) -> None:
        blocked.set()
        await asyncio.Event().wait()

    async with managed(session):
        manager = cache._events_manager
        manager._MAX_PENDING_EVENTS = 1
        listener = MapListener[Any, Any]().on_any(wait_forever)
        await ack(peer, cache.add_map_listener(listener, "k"), 5)
        if failure == "overflow":
            peer.feed(update())
            await blocked.wait()
            peer.feed(update())
            peer.feed(update())
        elif failure == "malformed":
            peer.feed(update(-1))
        elif failure == "storage":
            peer.feed(op.ints(7, 56, 10, -1))
        elif failure == "wrong-channel":
            peer.feed(op.ints(8) + update()[1:])
        elif failure == "late-ack":
            peer.reply(7, 10, 5, None)
        else:
            peer.reader.feed_eof()
        await gap.wait()
        assert peer.closed
        assert cache.active
        assert not cache.destroyed
        assert not manager._ready.is_set()
        assert not manager._callbacks
        await cache.remove_map_listener(listener, "k")
        assert not manager._key_map
        await manager._wait_ready()
        assert not session.is_ready()
        assert len(peer.sent) == 5


@pytest.mark.asyncio
async def test_gap_with_retained_and_departed_owners(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    gap = asyncio.Event()
    session.on(SessionLifecycleEvent.DISCONNECTED, gap.set)
    received: asyncio.Queue[Any] = asyncio.Queue()
    listener = MapListener[Any, Any]().on_any(received.put_nowait)
    departed: list[Any] = []
    old = MapListener[Any, Any]().on_any(departed.append)
    async with managed(session):
        await ack(peer, cache.add_map_listener(listener), 5)
        await cache.add_map_listener(old)
        manager = cache._events_manager
        previous = next(iter(manager._filter_id_listener_group_map))
        new = ready_peer()
        ensure_reply(new)
        monkeypatch.setattr(asyncio, "open_connection", new.connect)
        peer.reader.feed_eof()
        await gap.wait()
        await cache.remove_map_listener(old)
        while len(new.sent) < 5:
            await asyncio.sleep(0)
        current = next(iter(manager._filter_id_listener_group_map))
        assert current != previous
        new.feed(update(previous, value="stale"))
        new.feed(update(current))
        await asyncio.sleep(0)
        assert received.empty()
        assert not manager._ready.is_set()
        new.reply(7, 10, 5, None)
        assert (await received.get()).new == "new"
        assert not departed
        assert manager._ready.is_set()
        await cache.release()
        assert not manager._key_map
        assert not manager._filter_map
        assert len(new.sent) == 6


@pytest.mark.asyncio
async def test_canceled_subscription_leaves_no_owner(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        subscription = await start(peer, cache.add_map_listener(MapListener(), "k"))
        subscription.cancel()
        with pytest.raises(asyncio.CancelledError):
            await subscription
        assert not cache._events_manager._key_map
        assert peer.closed
        await cache.release()
        assert not cache.active


@pytest.mark.asyncio
async def test_event_overtakes_read_and_write_ack(peer: Peer) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        front = await ack(peer, cache.near(), 5)
        marker = next(iter(cache._events_manager._filter_id_listener_group_map))
        key = pof.Binary(_pof.encode("k"))
        pending = await start(peer, front.get("k"))
        peer.feed(update(marker))
        peer.reply(7, 10, 6, {key: pof.Binary(_pof.encode("old"))})
        assert await pending == "old"
        assert front.stats.size == 0
        refill = await start(peer, front.get("k"))
        peer.reply(7, 10, 7, {key: pof.Binary(_pof.encode("new"))})
        assert await refill == await front.get("k") == "new"
        assert front.stats.hits == 1
        write = await start(peer, cache.put("k", "local"))
        peer.feed(update(marker, value="later"))
        peer.reply(7, 10, 8, pof.Binary(_pof.encode("new")))
        assert await write == "new"
        assert front.stats.size == 0
        after = await start(peer, front.get("k"))
        peer.reply(7, 10, 9, {key: pof.Binary(_pof.encode("later"))})
        assert await after == "later"
        await cache.release()
        assert front.closed
        assert front.stats.size == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_interrupted_priming(peer: Peer, monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    session, cache = await public_cache(peer)
    prime = ready_peer()
    ensure_reply(prime)
    monkeypatch.setattr(asyncio, "open_connection", prime.connect)
    async with managed(session):
        seen: list[Any] = []
        adding = await start(peer, cache.add_map_listener(MapListener(priming=True).on_any(seen.append), "k"))
        peer.reply(7, 10, 5, None)
        while len(prime.sent) < 5:
            await asyncio.sleep(0)
        if cancel:
            adding.cancel()
            with pytest.raises(asyncio.CancelledError):
                await adding
            assert not session.is_ready()
            assert not cache._events_manager._key_map
        else:
            await cache.release()
            with pytest.raises(ConnectionError):
                await adding
            assert cache.released
            assert session.is_ready()
        assert prime.closed
        assert not seen


@pytest.mark.asyncio
async def test_replaced_channel_cannot_receive_from_old_connection(peer: Peer, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    old: Any = session
    async with managed(session):
        queue: asyncio.Queue[Any] = asyncio.Queue()
        await ack(peer, cache.add_map_listener(MapListener[Any, Any]().on_any(queue.put_nowait), "k"), 5)
        connection = old._connection
        channel = connection._caches["test"]
        delayed = connection.on_notification
        new = ready_peer()
        ensure_reply(new)
        monkeypatch.setattr(asyncio, "open_connection", new.connect)
        peer.reader.feed_eof()
        while len(new.sent) < 5:
            await asyncio.sleep(0)
        new.reply(7, 10, 5, None)
        await cache._events_manager._wait_ready()
        await delayed(channel, notice.event(wire.Response(update(value="late")[2:]), 10), False)
        await delayed(channel, None, True)
        new.feed(update())
        assert (await queue.get()).new == "new"
        assert cache.active
        assert session.is_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("destroy", [True, False])
async def test_retired_channel_notifications_before_reacquisition(peer: Peer, destroy: bool) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        if destroy:
            pending = await start(peer, cache.destroy())
            peer.feed(op.ints(2, 0, 1, 0, _pof._INT64, 5, 3, _pof._BOOLEAN, 1, -1))
            await pending
            assert cache.destroyed
        else:
            await cache.release()
            assert cache.released
        # CacheService can confirm destruction before Messaging closes
        # the old NamedCache channel. A release can race an in-flight event.
        peer.feed(op.ints(0, 20, 4, 0, _pof._INT32, 7, 1, _pof._NULL, -1) if destroy else update())
        ensure_reply(peer, 6 if destroy else 5)
        fresh: Any = await session.get_cache("test")
        assert fresh.active
        assert fresh is not cache
        # The proxy can now reuse channel 7. Do not suppress its notifications.
        seen: asyncio.Queue[Any] = asyncio.Queue()
        listener = MapListener[Any, Any]().on_any(seen.put_nowait)
        await ack(peer, fresh.add_map_listener(listener, "k"), 8 if destroy else 7)
        peer.feed(update(value="fresh"))
        assert (await seen.get()).new == "fresh"
        assert session.capabilities.extend_generation == 1
