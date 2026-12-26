# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Drive both real response readers with explicit events, errors and acknowledgements."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest
import pytest_asyncio

from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.cache_service_messages_v1_pb2 import MapListenerRequest as ListenerRequest
from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheResponse, ResponseType
from coherence.client import StreamHandler
from coherence.event import MapListener, _MapEventsManagerV0, _MapEventsManagerV1
from coherence.filter import Filters, MapEventFilter
from coherence.messages_pb2 import MapListenerRequest, MapListenerResponse
from coherence.proxy_service_messages_v1_pb2 import ProxyResponse
from coherence.serialization import JSONSerializer
from coherence.util import RequestFactoryV1

pytestmark = pytest.mark.asyncio


class Wire:
    def __init__(self, version: int) -> None:
        self.version = version
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.writes: asyncio.Queue[Any] = asyncio.Queue()
        self.cancel = MagicMock()
        self.read = self.inbox.get
        self.write = self.writes.put
        self.serializer = JSONSerializer()
        self.session = MagicMock(scope="")
        self.session.options.request_timeout_seconds = 2
        self.cache = MagicMock()
        self.cache.name = "events"
        self.manager: Any
        if version == 0:
            client = MagicMock()
            client.events.return_value = self
            self.manager = _MapEventsManagerV0(self.cache, self.session, client, self.serializer, MagicMock())
        else:
            factory = RequestFactoryV1(
                "events", 1, "", self.serializer, lambda: self.session.options.request_timeout_seconds
            )
            self.manager = _MapEventsManagerV1(self.cache, self.session, self.serializer, MagicMock(), factory)
            self.handler = StreamHandler(self.session, factory, self.manager)
            self.cache._stream_handler = self.handler
            self.handler._stream = self
            self.handler._background_tasks.add(asyncio.create_task(self.handler.handle_response(self)))

    async def next(self) -> Any:
        request = await asyncio.wait_for(self.writes.get(), 1)
        if self.version == 0:
            return request
        message = NamedCacheRequest()
        assert request.message.Unpack(message)
        listener = ListenerRequest()
        assert message.message.Unpack(listener)
        return MagicMock(uid=request.id, subscribe=listener.subscribe, filterId=listener.filterId, lite=listener.lite)

    def respond(self, request: Any, *, fail: bool = False, wrong: bool = False) -> None:
        response: Any
        if self.version:
            response = ProxyResponse(id=request.uid + 100000 if wrong else request.uid)
            if fail:
                response.error.message = "rejected"
            else:
                response.complete.SetInParent()
        else:
            response = MapListenerResponse()
            ack = response.subscribed if request.subscribe else response.unsubscribed
            if fail:
                ack = response.error
                ack.message = "rejected"
            ack.uid = "wrong" if wrong else request.uid
        self.inbox.put_nowait(response)

    async def event(self, *ids: int) -> None:
        key = self.serializer.serialize("a")
        value = self.serializer.serialize("value")
        if self.version:
            message = MapEventMessage(id=1, key=key, newValue=value, filterIds=ids)
            cache = NamedCacheResponse(type=ResponseType.MapEvent, cacheId=1)
            cache.message.Pack(message)
            response = ProxyResponse()
            response.message.Pack(cache)
            self.inbox.put_nowait(response)
        else:
            legacy = MapListenerResponse()
            legacy.event.id = 1
            legacy.event.key = key
            legacy.event.newValue = value
            legacy.event.filterIds.extend(ids)
            self.inbox.put_nowait(legacy)

    async def change(self, coroutine: Any, *, fail: bool = False) -> Any:
        task = asyncio.create_task(coroutine)
        request = await self.next()
        self.respond(request, fail=fail)
        if fail:
            with pytest.raises(Exception, match="rejected"):
                await task
        else:
            await task
        return request

    def check_idle(self) -> None:
        assert self.writes.empty()
        assert not (self.handler._observers if self.version else self.manager._pending)

    async def close(self) -> None:
        self.manager._close()
        if self.version:
            await self.handler.close()
        await asyncio.sleep(0)


@pytest_asyncio.fixture(params=[0, 1], ids=["v0", "v1"])
async def wire(request: pytest.FixtureRequest) -> AsyncIterator[Wire]:
    transport = Wire(request.param)
    try:
        if not transport.version:
            await transport.change(transport.manager._ensure_stream())
        yield transport
        transport.check_idle()
    finally:
        await transport.close()


@pytest.mark.parametrize("fail", [False, True])
async def test_init_requires_matching_ack(fail: bool) -> None:
    wire = Wire(0)
    task = asyncio.create_task(wire.manager._ensure_stream())
    request = await wire.next()
    assert request.type == MapListenerRequest.RequestType.INIT
    wire.respond(request, fail=fail, wrong=not fail)
    with pytest.raises(RuntimeError, match="rejected|acknowledgement"):
        await task
    wire.cancel.assert_called_once()
    assert wire.manager._event_stream is None
    await wire.close()


async def test_pre_ack_routes_all_matching_ids_and_rolls_back_only_the_rejected_group(wire: Wire) -> None:
    m = wire.manager
    events: asyncio.Queue[str] = asyncio.Queue()
    first = MapListener().on_inserted(lambda e: events.put_nowait("first"))
    second = MapListener().on_inserted(lambda e: events.put_nowait("second"))
    a = await wire.change(m._register_filter_listener(first, Filters.always()))
    task = asyncio.create_task(m._register_filter_listener(second, Filters.equals("tag", 1)))
    b = await wire.next()
    assert a.filterId != b.filterId
    wire.respond(b, wrong=True)
    await wire.event(a.filterId, b.filterId)
    assert await asyncio.wait_for(events.get(), 1) == "first"
    assert await asyncio.wait_for(events.get(), 1) == "second"
    assert not task.done()
    wire.respond(b, fail=True)
    with pytest.raises(Exception, match="rejected"):
        await task
    assert set(m._filter_id_listener_group_map) == {a.filterId}
    assert len(m._filter_map) == 1
    await wire.event(a.filterId, b.filterId)
    assert await asyncio.wait_for(events.get(), 1) == "first"
    remove = await wire.change(m._remove_filter_listener(first, Filters.always()))
    assert remove.filterId == a.filterId and not remove.subscribe
    assert events.empty() and not m._filter_map and not m._filter_id_listener_group_map


async def test_shared_filters_lite_full_and_failed_downgrade(wire: Wire) -> None:
    m = wire.manager
    one, two, user = MapListener(), MapListener(), MapListener()
    raw = Filters.equals("tag", "x")
    wrapped = MapEventFilter.from_filter(Filters.equals("tag", "x"))
    first = await wire.change(m._register_filter_listener(one, raw, True))
    assert first.lite
    await m._register_filter_listener(two, wrapped, True)
    await m._remove_filter_listener(MapListener(), raw)
    await m._register_filter_listener(one, raw, True)
    wire.check_idle()
    await wire.change(m._register_filter_listener(user, raw), fail=True)
    group = m._filter_id_listener_group_map[first.filterId]
    assert group.listeners == {one: True, two: True}
    upgrade = await wire.change(m._register_filter_listener(user, raw))
    assert not upgrade.lite and upgrade.filterId == first.filterId
    await m._remove_filter_listener(one, raw)
    assert group.listeners == {two: True, user: False}

    for reject in [True, False]:
        task = asyncio.create_task(m._remove_filter_listener(user, raw))
        remove = await wire.next()
        assert not remove.subscribe and remove.filterId == first.filterId
        wire.respond(remove)
        add = await wire.next()
        assert add.subscribe and add.lite and add.filterId == first.filterId
        wire.respond(add, fail=reject)
        if reject:
            restore = await wire.next()
            assert restore.subscribe and not restore.lite and restore.filterId == first.filterId
            wire.respond(restore)
            with pytest.raises(Exception, match="rejected"):
                await task
            assert group.listeners == {two: True, user: False}
        else:
            await task

    last = await wire.change(m._remove_filter_listener(two, raw))
    assert not last.subscribe and last.filterId == first.filterId
    assert not m._filter_id_listener_group_map and not m._filter_map


@pytest.mark.parametrize("cancel", [False, True])
async def test_abandoned_subscription_is_undone(wire: Wire, cancel: bool) -> None:
    m = wire.manager
    wire.session.options.request_timeout_seconds = 0.15
    task = asyncio.create_task(m._register_key_listener(MapListener(), "a", True))
    original = await wire.next()
    assert original.subscribe
    if cancel:
        task.cancel()
    undo = await wire.next()
    assert not undo.subscribe and undo.uid != original.uid
    wire.respond(original)
    wire.respond(undo)
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task
    assert not m._key_map


async def test_reconnect_waits_for_all_groups_and_close_is_idempotent(wire: Wire) -> None:
    m = wire.manager
    listener = MapListener()
    await wire.change(m._register_key_listener(listener, "a", True))
    original = await wire.change(m._register_filter_listener(listener, None))
    if wire.version:
        # Leave the old reader suspended until a new request is in flight.
        stale = wire.inbox
        wire.handler._on_disconnect()
        wire.session.format = "json"
        wire.cache._ensure_cache = AsyncMock()
        wire.inbox = asyncio.Queue()
        stream = MagicMock(write=wire.write, read=wire.inbox.get)
        wire.handler._proxy_stub = MagicMock()
        wire.handler._proxy_stub.subChannel.return_value = stream
        task = asyncio.create_task(wire.handler._on_reconnect())
        request = await asyncio.wait_for(wire.writes.get(), 1)
        assert request.HasField("init")
        reply = ProxyResponse(id=request.id)
        reply.init.protocolVersion = 1
        wire.inbox.put_nowait(reply)
    else:
        m._disconnect()
        task = asyncio.create_task(m._reconnect())
        init = await wire.next()
        assert init.type == MapListenerRequest.RequestType.INIT
        wire.respond(init)
    key = await wire.next()
    assert key.lite
    if wire.version:
        wire.cache._ensure_cache.assert_awaited_once()
        obsolete = ProxyResponse(id=key.uid)
        obsolete.error.message = "stale stream"
        stale.put_nowait(obsolete)
        await asyncio.sleep(0)
        assert key.uid in wire.handler._observers
    wire.respond(key)
    filt = await wire.next()
    assert filt.filterId == original.filterId
    assert not task.done()
    wire.respond(filt)
    await task
    await wire.change(m._remove_key_listener(listener, "a"), fail=True)
    assert "a" in m._key_map
    await wire.close()
    await wire.close()
    assert not m._filter_map and not m._key_map and not m._filter_id_listener_group_map


@pytest.mark.parametrize("eof", [False, True])
async def test_stream_loss_fails_pending_change_and_retains_only_confirmed_routes(wire: Wire, eof: bool) -> None:
    m = wire.manager
    listener = MapListener()
    await wire.change(m._register_key_listener(listener, "a"))
    task = asyncio.create_task(m._register_filter_listener(MapListener(), None))
    await wire.next()
    if eof:
        wire.inbox.put_nowait(grpc.aio.EOF)
    elif wire.version:
        wire.handler._on_disconnect()
    else:
        m._disconnect()
    with pytest.raises(ConnectionError, match="closed|disconnected"):
        await asyncio.wait_for(task, 1)
    assert set(m._key_map) == {"a"}
    assert not m._filter_map and not m._filter_id_listener_group_map
    wire.check_idle()


async def test_cancel_during_write_does_not_cancel_other_subscriptions(wire: Wire) -> None:
    m = wire.manager
    await wire.change(m._register_key_listener(MapListener(), "a"))
    resume = asyncio.Event()
    completed = asyncio.Event()

    async def delayed_write(item: Any) -> None:
        await wire.writes.put(item)
        await resume.wait()
        completed.set()

    wire.write = delayed_write
    task = asyncio.create_task(m._register_key_listener(MapListener(), "b"))
    await wire.next()
    task.cancel()
    await asyncio.sleep(0)
    assert wire.writes.empty()
    resume.set()
    remove = await wire.next()
    assert completed.is_set() and not remove.subscribe
    wire.respond(remove)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(m._key_map) == {"a"}
    wire.cancel.assert_not_called()


async def test_wrong_ack_kind_cannot_remove_a_listener() -> None:
    wire = Wire(0)
    try:
        await wire.change(wire.manager._ensure_stream())
        listener = MapListener()
        await wire.change(wire.manager._register_key_listener(listener, "a"))
        task = asyncio.create_task(wire.manager._remove_key_listener(listener, "a"))
        request = await wire.next()
        response = MapListenerResponse()
        response.subscribed.uid = request.uid
        wire.inbox.put_nowait(response)
        with pytest.raises(RuntimeError, match="Expected unsubscribed"):
            await task
        assert set(wire.manager._key_map) == {"a"}
        wire.check_idle()
    finally:
        await wire.close()


async def test_close_wakes_pending_registration_and_forgets_all_routes(wire: Wire) -> None:
    m = wire.manager
    await wire.change(m._register_filter_listener(MapListener(), None))
    task = asyncio.create_task(m._register_key_listener(MapListener(), "a"))
    await wire.next()
    await wire.close()
    with pytest.raises(ConnectionError, match="closed"):
        await asyncio.wait_for(task, 1)
    assert not m._filter_map and not m._key_map and not m._filter_id_listener_group_map
    with pytest.raises(ConnectionError, match="closed"):
        await m._register_key_listener(MapListener(), "a")
    wire.check_idle()
