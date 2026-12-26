# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue, Int32Value

from coherence import request_timeout
from coherence.cache_service_messages_v1_pb2 import NamedCacheResponse
from coherence.client import StreamHandler
from coherence.proxy_service_messages_v1_pb2 import ProxyRequest
from coherence.serialization import JSONSerializer
from coherence.util import IntValueTransformer, PagingDispatcher, ResponseObserver, StreamingDispatcher

pytestmark = pytest.mark.asyncio


class Handler:
    def __init__(self) -> None:
        self.observers: dict[int, ResponseObserver] = {}
        self.send_proxy_request = AsyncMock()
        self.idle = asyncio.Event()

    def register_observer(self, observer: ResponseObserver) -> None:
        assert observer.id not in self.observers
        self.observers[observer.id] = observer
        self.idle.clear()

    def deregister_observer(self, observer: ResponseObserver) -> None:
        self.observers.pop(observer.id, None)
        if not self.observers:
            self.idle.set()


def row(value: int) -> NamedCacheResponse:
    response = NamedCacheResponse()
    response.message.Pack(Int32Value(value=value))
    return response


def cookie(value: bytes) -> NamedCacheResponse:
    response = NamedCacheResponse()
    response.message.Pack(BytesValue(value=value))
    return response


def stream(request_id: int = 1) -> StreamingDispatcher[int]:
    return StreamingDispatcher(10, ProxyRequest(id=request_id), IntValueTransformer(JSONSerializer()))


def pages(cookies: list[bytes]) -> PagingDispatcher[int]:
    def next_page(token: bytes) -> ProxyRequest:
        cookies.append(token)
        return ProxyRequest(id=1 + len(cookies))

    return PagingDispatcher(10, ProxyRequest(id=1), next_page, IntValueTransformer(JSONSerializer()))


@pytest.mark.parametrize("paged", [False, True])
async def test_burst_before_iteration(paged: bool) -> None:
    dispatcher: StreamingDispatcher[int]
    if paged:
        dispatcher = pages([])
        dispatcher._next(cookie(b""))
    else:
        dispatcher = stream()

    for value in (1, 2, 3):
        dispatcher._next(row(value))
    dispatcher._done()

    assert [value async for value in dispatcher] == [1, 2, 3]
    with pytest.raises(StopAsyncIteration):
        await anext(dispatcher)


async def test_pages_are_requested_on_demand() -> None:
    handler = Handler()
    cookies: list[bytes] = []
    dispatcher = pages(cookies)

    def reply(request: ProxyRequest) -> None:
        observer = handler.observers[request.id]
        token, values = {1: (b"second", [1, 2]), 2: (b"third", []), 3: (b"", [3, 4])}[request.id]
        observer._next(cookie(token))
        for value in values:
            observer._next(row(value))
        observer._done()

    handler.send_proxy_request.side_effect = reply
    await dispatcher.dispatch(handler)
    assert await anext(dispatcher) == 1
    assert await anext(dispatcher) == 2
    assert cookies == []
    assert not handler.observers
    assert [value async for value in dispatcher] == [3, 4]
    assert cookies == [b"second", b"third"]
    assert not handler.observers


@pytest.mark.parametrize("paged", [False, True])
async def test_slow_consumer_overflow_is_isolated(paged: bool) -> None:
    handler = Handler()
    cookies: list[bytes] = []
    slow = pages(cookies) if paged else stream()
    slow._MAX_BUFFERED_RESULTS = 2
    fast = stream(2)
    await slow.dispatch(handler)
    await fast.dispatch(handler)
    if paged:
        slow._next(cookie(b"next"))
    slow._next(row(1))
    fast._next(row(7))
    slow._next(row(2))
    slow._next(row(3))
    assert handler.observers == {2: fast}
    slow._done()
    fast._next(row(8))
    fast._done()

    assert [value async for value in fast] == [7, 8]
    assert await anext(slow) == 1
    assert await anext(slow) == 2
    with pytest.raises(BufferError, match="incomplete"):
        await anext(slow)
    assert cookies == []
    assert not handler.observers


async def test_server_error_terminates_page_after_buffered_rows() -> None:
    handler = Handler()
    cookies: list[bytes] = []
    dispatcher = pages(cookies)
    await dispatcher.dispatch(handler)
    dispatcher._next(cookie(b"next"))
    dispatcher._next(row(1))
    dispatcher._err(RuntimeError("server error"))
    dispatcher._next(row(2))
    dispatcher._done()
    assert await anext(dispatcher) == 1
    with pytest.raises(RuntimeError, match="server error"):
        await anext(dispatcher)
    assert cookies == []
    assert not handler.observers


@pytest.mark.parametrize("missing", [False, True])
async def test_invalid_cookie_fails_the_scan(missing: bool) -> None:
    handler = Handler()
    dispatcher = pages([])
    await dispatcher.dispatch(handler)
    if not missing:
        dispatcher._next(row(123))
    dispatcher._done()
    with pytest.raises(ValueError, match="paging cookie"):
        await anext(dispatcher)
    assert not handler.observers


async def test_cancellation_while_waiting_for_a_row() -> None:
    handler = Handler()
    dispatcher = stream()
    await dispatcher.dispatch(handler)
    consumer = asyncio.create_task(dispatcher.__anext__())
    await asyncio.sleep(0)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert not handler.observers
    assert dispatcher._deadline is None
    dispatcher._next(row(1))
    with pytest.raises(StopAsyncIteration):
        await anext(dispatcher)


async def test_close_abandons_buffer_and_does_not_request_another_page() -> None:
    handler = Handler()
    cookies: list[bytes] = []
    dispatcher = pages(cookies)
    await dispatcher.dispatch(handler)
    dispatcher._next(cookie(b"next"))
    dispatcher._next(row(1))
    dispatcher._next(row(2))
    assert await anext(dispatcher) == 1
    await dispatcher.aclose()
    dispatcher._done()
    assert [value async for value in dispatcher] == []
    assert cookies == []
    assert not handler.observers
    assert dispatcher._deadline is None


async def test_deadline_cleans_up_even_without_iteration() -> None:
    handler = Handler()
    dispatcher = stream()
    async with request_timeout(seconds=0.01):
        await dispatcher.dispatch(handler)
    await asyncio.wait_for(handler.idle.wait(), 1)
    assert not handler.observers
    with pytest.raises(TimeoutError):
        await anext(dispatcher)


async def test_page_boundary_preserves_original_deadline() -> None:
    handler = Handler()
    dispatcher = pages([])
    await dispatcher.dispatch(handler)
    dispatcher._next(cookie(b"next"))
    dispatcher._next(row(1))
    dispatcher._done()
    dispatcher._expires_at = asyncio.get_running_loop().time()
    assert await anext(dispatcher) == 1
    with pytest.raises(TimeoutError):
        await anext(dispatcher)
    handler.send_proxy_request.assert_awaited_once()
    assert not handler.observers


async def test_send_failure_on_next_page() -> None:
    handler = Handler()
    dispatcher = pages([])
    await dispatcher.dispatch(handler)
    dispatcher._next(cookie(b"next"))
    dispatcher._done()
    handler.send_proxy_request.side_effect = ConnectionError("write failed")
    with pytest.raises(ConnectionError, match="write failed"):
        await anext(dispatcher)
    assert not handler.observers


async def test_transform_error_is_reported_to_the_consumer() -> None:
    handler = Handler()
    transformer = MagicMock()
    transformer.transform.side_effect = ValueError("bad row")
    dispatcher: StreamingDispatcher[int] = StreamingDispatcher(10, ProxyRequest(id=1), transformer)
    await dispatcher.dispatch(handler)
    dispatcher._next(row(1))
    with pytest.raises(ValueError, match="bad row"):
        await anext(dispatcher)
    assert not handler.observers


async def test_timeout_while_sending() -> None:
    handler = Handler()

    async def stalled_write(request: ProxyRequest) -> None:
        await asyncio.Event().wait()

    handler.send_proxy_request.side_effect = stalled_write
    dispatcher = stream()
    async with request_timeout(seconds=0.01):
        await dispatcher.dispatch(handler)
    with pytest.raises(TimeoutError):
        await anext(dispatcher)
    assert not handler.observers


def channel(wire: MagicMock) -> StreamHandler:
    handler = StreamHandler(MagicMock(), MagicMock(), MagicMock())
    wire.read = asyncio.Event().wait
    handler._stream = wire
    return handler


async def test_close_between_pages_does_not_reopen_the_channel() -> None:
    wire = MagicMock()
    wire.write = AsyncMock()
    handler = channel(wire)
    dispatcher = pages([])
    await dispatcher.dispatch(handler)
    dispatcher._next(cookie(b"next"))
    dispatcher._next(row(1))
    dispatcher._done()
    await handler.close()

    assert await anext(dispatcher) == 1
    with pytest.raises(ConnectionError, match="closed"):
        await anext(dispatcher)
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(dispatcher), 1)
    wire.write.assert_awaited_once()
    assert not handler._observers


async def test_cancelling_a_write_preserves_the_shared_stream() -> None:
    started = asyncio.Event()
    resume = asyncio.Event()
    written: list[int] = []

    async def write(request: ProxyRequest) -> None:
        if request.id == 1:
            started.set()
            await resume.wait()
        written.append(request.id)

    wire = MagicMock()
    wire.write = write
    handler = channel(wire)
    first = stream()
    second = stream(2)
    try:
        pending = asyncio.create_task(first.dispatch(handler))
        await asyncio.wait_for(started.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not handler._observers

        following = asyncio.create_task(second.dispatch(handler))
        await asyncio.sleep(0)
        assert not following.done()
        resume.set()
        await asyncio.wait_for(following, 1)
        assert written == [1, 2]
        assert handler._observers == {2: second}
    finally:
        resume.set()
        await handler.close()

    with pytest.raises(ConnectionError, match="closed"):
        await anext(second)
    assert not handler._observers
    assert second._deadline is None
