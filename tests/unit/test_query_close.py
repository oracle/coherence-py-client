# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import QueryIterator
from coherence.client import NamedCacheClient
from coherence.messages_pb2 import EntryResult
from coherence.serialization import JSONSerializer
from coherence.util import RequestFactory
from tests.unit.test_streaming import Handler, channel, cookie, pages, row, stream

pytestmark = pytest.mark.asyncio
codec = JSONSerializer()


class Call:
    """A dedicated RPC. Cancellation can wake the reader with an error or one final row."""

    def __init__(self, *items: Any, late: bool = False) -> None:
        self.items = iter(items)
        self.late = late
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.cancellations = 0
        self.finished = False

    def __aiter__(self) -> "Call":
        return self

    async def __anext__(self) -> Any:
        item = next(self.items, None)
        if item is None:
            self.finished = True
            raise StopAsyncIteration
        if isinstance(item, Exception):
            self.finished = True
            raise item
        if item == "hold":
            self.started.set()
            await self.cancelled.wait()
            if not self.late:
                raise asyncio.CancelledError
            return next(self.items)
        return item

    def done(self) -> bool:
        return self.finished

    def cancel(self) -> None:
        self.cancellations += 1
        self.cancelled.set()


def client(operation: str, paged: bool, *calls: Call) -> tuple[Any, Any]:
    cache = MagicMock(active=True)
    cache._session._wait_for_ready = AsyncMock()
    cache._request_factory = RequestFactory("test", "", codec)
    if paged:
        method = "nextKeySetPage" if operation == "keys" else "nextEntrySetPage"
    else:
        method = {"keys": "keySet", "entries": "entrySet", "values": "values"}[operation]
    rpc = getattr(cache._client_stub, method)
    rpc.side_effect = calls
    return cache, rpc


@pytest.mark.parametrize("operation", ["keys", "entries", "values"])
@pytest.mark.parametrize("paged", [False, True])
@pytest.mark.parametrize("exit_kind", ["cancel", "close", "late"])
async def test_v0_pending_read(operation: str, paged: bool, exit_kind: str) -> None:
    keys = operation == "keys"
    header = BytesValue(value=b"next") if keys else EntryResult(cookie=b"next")
    key = codec.serialize_key("a")
    item = BytesValue(value=key) if keys or (operation == "values" and not paged) else EntryResult(key=key, value=key)
    call = Call(*([header] if paged else []), "hold", item, late=exit_kind == "late")
    cache, rpc = client(operation, paged, call)
    rows = await getattr(NamedCacheClient, operation)(cache, by_page=paged)
    assert isinstance(rows, QueryIterator)
    pending = asyncio.ensure_future(anext(rows))
    await asyncio.wait_for(call.started.wait(), 1)
    if exit_kind == "cancel":
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        await rows.aclose()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 1)
    await rows.aclose()
    assert [v async for v in rows] == []
    assert call.cancellations == 1
    rpc.assert_called_once()


async def test_v0_close_before_first_page_and_after_last_cookie() -> None:
    call = Call(
        EntryResult(cookie=b""),
        EntryResult(value=codec.serialize("first")),
        EntryResult(value=codec.serialize("second")),
    )
    cache, rpc = client("values", True, call)
    unopened = await NamedCacheClient.values(cache, by_page=True)
    await unopened.aclose()
    assert [v async for v in unopened] == []
    rpc.assert_not_called()
    rows = await NamedCacheClient.values(cache, by_page=True)
    assert await anext(rows) == "first"
    await rows.aclose()
    await rows.aclose()
    assert call.cancellations == 1 and [v async for v in rows] == []
    rpc.assert_called_once()


async def test_v0_page_failure_is_terminal_after_rows_and_empty_page() -> None:
    first = Call(EntryResult(cookie=b"two"))
    second = Call(
        EntryResult(cookie=b"three"),
        *(EntryResult(value=codec.serialize(v)) for v in ["a", None, "a"]),
        ConnectionError("lost"),
    )
    cache, rpc = client("values", True, first, second)
    rows = await NamedCacheClient.values(cache, by_page=True)
    assert [await anext(rows) for _ in range(3)] == ["a", None, "a"]
    with pytest.raises(ConnectionError, match="lost"):
        await anext(rows)
    assert [v async for v in rows] == []
    assert [call.args[0].cookie for call in rpc.call_args_list] == [b"", b"two"]


async def test_v0_page_missing_cookie_is_terminal() -> None:
    cache, rpc = client("keys", True, Call())
    rows = await NamedCacheClient.keys(cache, by_page=True)
    with pytest.raises(ValueError, match="paging cookie"):
        await anext(rows)
    assert [v async for v in rows] == []
    rpc.assert_called_once()


@pytest.mark.parametrize("cancel", [False, True])
async def test_v1_retire_pending_page_ignore_late_replies_and_reuse(cancel: bool) -> None:
    handler = Handler()
    tokens: list[bytes] = []
    rows = pages(tokens)
    await rows.dispatch(handler)
    rows._next(cookie(b"second"))
    rows._done()
    started = asyncio.Event()

    async def send(request: Any) -> None:
        started.set()

    handler.send_proxy_request.side_effect = send
    pending = asyncio.create_task(rows.__anext__())
    await asyncio.wait_for(started.wait(), 1)
    assert list(handler.observers) == [2]
    if cancel:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        await rows.aclose()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 1)
    await rows.aclose()
    assert not handler.observers and rows._deadline is None
    other = stream(3)
    await other.dispatch(handler)
    rows._next(cookie(b"third"))
    rows._next(row(99))
    rows._err(RuntimeError("late"))
    assert handler.observers == {3: other}
    other._next(row(12))
    other._done()
    assert [v async for v in other] == [12]
    assert [v async for v in rows] == [] and tokens == [b"second"]


async def test_v1_close_queued_continuation_does_not_write_or_cancel_shared_channel() -> None:
    wire = MagicMock()
    wire.write = AsyncMock()
    handler = channel(wire)
    rows = pages([])
    try:
        await rows.dispatch(handler)
        rows._next(cookie(b"second"))
        rows._done()
        async with handler._write_lock:
            pending = asyncio.create_task(rows.__anext__())
            async with asyncio.timeout(1):
                while 2 not in handler._observers:
                    await asyncio.sleep(0)
            await rows.aclose()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(pending, 1)
            assert not handler._observers
        other = stream(3)
        await asyncio.wait_for(other.dispatch(handler), 1)
        other._done()
        assert [call.args[0].id for call in wire.write.await_args_list] == [1, 3]
        wire.cancel.assert_not_called()
    finally:
        await handler.close()


async def test_v1_cancelled_continuation_write_is_not_clean_eof() -> None:
    handler = Handler()
    rows = pages([])
    await rows.dispatch(handler)
    rows._next(cookie(b"second"))
    rows._done()
    handler.send_proxy_request.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await anext(rows)
    assert not handler.observers and [item async for item in rows] == []
