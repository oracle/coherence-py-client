# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise the real entries paths with controlled v0 streams and v1 responses."""

import asyncio
from types import MethodType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Extractors, Filters, _pof, request_timeout
from coherence._repair import RepairQuery
from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheResponse, QueryRequest
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from coherence.filter import Filter, MapEventFilter
from coherence.messages_pb2 import Entry
from coherence.pof import PofContext
from coherence.proxy_service_messages_v1_pb2 import ProxyRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from coherence.util import RequestFactory, RequestFactoryV1, ResponseObserver
from tests.pof_types import Key, register_key

pytestmark = pytest.mark.asyncio


class Transport:
    """Leave a request open after its first row to control its terminal state."""

    def __init__(self, version: int, serializer: Serializer):
        self.serializer = serializer
        self.version = version
        self.filters: list[bytes] = []
        self.observers: dict[int, ResponseObserver] = {}
        self.sent = asyncio.Event()
        self.rows: asyncio.Queue[Any] = asyncio.Queue()
        self.cancel = MagicMock()
        self.done = MagicMock(return_value=False)
        self.cache = MagicMock(active=True, _default_expiry=0)
        session = self.cache.session = self.cache._session
        session._serializer = serializer
        session.options.request_timeout_seconds = 5
        session._wait_for_ready = AsyncMock()
        if version:
            self.cache._view_entries = MethodType(NamedCacheClientV1._view_entries, self.cache)
            self.cache._request_factory = RequestFactoryV1("test", 1, "", serializer, lambda: 5)
            self.cache._stream_handler = self
        else:
            self.cache._view_entries = MethodType(NamedCacheClient._view_entries, self.cache)
            self.cache._request_factory = RequestFactory("test", "", serializer)
            self.cache._client_stub.entrySet.side_effect = self.open

    def open(self, request: Any) -> "Transport":
        self.filters.append(request.filter)
        self.sent.set()
        return self

    def __aiter__(self) -> "Transport":
        return self

    async def __anext__(self) -> Entry:
        item = await self.rows.get()
        if item is None:
            self.done.return_value = True
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item

    def register_observer(self, observer: ResponseObserver) -> None:
        self.observers[observer.id] = observer

    def deregister_observer(self, observer: ResponseObserver) -> None:
        self.observers.pop(observer.id)

    async def send_proxy_request(self, request: ProxyRequest) -> None:
        cache = NamedCacheRequest()
        assert request.message.Unpack(cache)
        query = QueryRequest()
        assert cache.message.Unpack(query)
        self.open(query)

    def row(self, key: bytes, value: bytes) -> None:
        if self.version:
            response = NamedCacheResponse()
            response.message.Pack(BinaryKeyAndValue(key=key, value=value))
            next(iter(self.observers.values()))._next(response)
        else:
            self.rows.put_nowait(Entry(key=key, value=value))

    def finish(self, error: Exception | None = None) -> None:
        if self.version:
            observer = next(iter(self.observers.values()))
            if error is None:
                observer._done()
            else:
                observer._err(error)
        else:
            self.rows.put_nowait(error)

    def assert_closed(self) -> None:
        assert not self.observers
        if not self.version:
            self.cancel.assert_called_once()
        self.cache._near_cache.get.assert_not_called()
        self.cache.contains_key.assert_not_called()
        self.cache.get_all.assert_not_called()


@pytest.fixture(params=[0, 1])
def wire(request: pytest.FixtureRequest) -> Transport:
    return Transport(request.param, JSONSerializer())


async def test_complete_membership_and_frozen_predicate(wire: Transport) -> None:
    source = [Filters.greater(Extractors.identity(), 10)]
    predicate = Filters.all(source)
    query = RepairQuery(wire.cache, predicate)
    encode = wire.serializer.serialize
    expected = encode(Filters.for_keys(predicate, ["a", "gone", "left"]))
    source.clear()
    removal, upsert = query.remove_filter, query.upsert_filter
    assert (removal.mask, upsert.mask) == (0x14, 0x29)
    assert encode(removal.filter) == encode(upsert.filter)
    removal.filter = None
    assert encode(query.remove_filter.filter) == encode(upsert.filter)
    assert await query.read([]) == {} and not wire.filters
    task = asyncio.create_task(query.read(["a", "gone", "a", "left"]))
    await asyncio.wait_for(wire.sent.wait(), 1)
    assert wire.filters == [expected]
    wire.row(encode("a"), encode(17))
    await asyncio.sleep(0)
    assert not task.done()
    wire.finish()
    result = await task
    assert {k: e.value for k, e in result.items()} == {encode("a"): 17}
    assert not wire.observers
    wire.cancel.assert_not_called()


@pytest.mark.parametrize("failure", ["cancel", "error", "malformed", "unexpected", "duplicate", "empty", "timeout"])
async def test_interrupted_after_row(wire: Transport, failure: str) -> None:
    query = RepairQuery(wire.cache, Filters.always())
    encode = wire.serializer.serialize
    async with request_timeout(0.1 if failure == "timeout" else 5):
        task = asyncio.create_task(query.read(["a", "b"]))
    await asyncio.wait_for(wire.sent.wait(), 1)
    wire.row(encode("a"), encode(False))
    await asyncio.sleep(0)
    assert not task.done()
    error: type[BaseException] = ValueError
    if failure == "cancel":
        error = asyncio.CancelledError
        task.cancel()
    elif failure == "error":
        error = ConnectionError
        wire.finish(ConnectionError("broken stream"))
    elif failure == "timeout":
        error = TimeoutError
    elif failure == "malformed":
        wire.row(encode("b"), b"broken")
    elif failure == "empty":
        wire.row(encode("b"), b"")
    else:
        wire.row(encode("a" if failure == "duplicate" else "other"), encode(0))
    with pytest.raises(error):
        await task
    wire.assert_closed()
    assert len(wire.filters) == 1


async def test_cancel_before_ready(wire: Transport) -> None:
    waiting = asyncio.Event()

    async def block() -> None:
        waiting.set()
        await asyncio.Event().wait()

    wire.cache.session._wait_for_ready.side_effect = block
    query = RepairQuery(wire.cache, Filters.always())
    task = asyncio.create_task(query.read())
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not wire.filters and not wire.observers


async def test_unverified_key_conversion_rescans_and_narrows(wire: Transport) -> None:
    query = RepairQuery(wire.cache, Filters.always())
    encode = wire.serializer.serialize
    task = asyncio.create_task(query.read([2**32, "🥁", True, 1]))
    await asyncio.wait_for(wire.sent.wait(), 1)
    assert wire.filters == [encode(Filters.always())]
    for key, value in [("outside", 3), (True, False), (1, 0), (2**32, None)]:
        wire.row(encode(key), encode(value))
    wire.row(b"\x15" + '"🥁"'.encode(), encode(5))
    wire.finish()
    rows = await task
    assert len(rows) == 4
    assert rows[encode(2**32)].value is None
    assert rows[encode(True)].value is False
    assert type(rows[encode(1)].value) is int and rows[encode(1)].value == 0
    assert rows[encode("🥁")].value == 5


async def test_capacity_never_truncates(wire: Transport) -> None:
    query = RepairQuery(wire.cache, Filters.always(), max_entries=1, max_dirty_keys=1)
    with pytest.raises(BufferError, match="Dirty"):
        await query.read(["a", "b"])
    assert not wire.filters
    task = asyncio.create_task(query.read())
    await asyncio.wait_for(wire.sent.wait(), 1)
    for k in ["a", "b"]:
        wire.row(wire.serializer.serialize(k), wire.serializer.serialize(None))
    with pytest.raises(BufferError, match="entry"):
        await task
    wire.assert_closed()


async def test_invalid_predicates_fail_before_rpc(wire: Transport) -> None:
    class PagingFilter(Filter):
        pass

    for bad in (
        PagingFilter(),
        Filters.for_keys(Filters.always(), ["a"]),
        Filters.always().associated_with("a"),
        Filters.always().in_partitions(257, [0]),
        MapEventFilter(7),
        Filters.like(Extractors.key("next()"), "%"),
        Filters.regex("user.next()", ".*"),
        Filters.contains(Extractors.extract("a,b"), "a"),
        Filters.contains_all(Extractors.key("user.next()"), {"a"}),
        Filters.greater("next()", 0),
        Filters.negate(Filters.event(Filters.always())),
    ):
        with pytest.raises(ValueError, match="Unsupported view"):
            RepairQuery(wire.cache, Filters.all([bad]))
    children: list[Filter] = []
    cycle = Filters.all(children)
    cycle.filters.append(cycle)
    with pytest.raises(ValueError, match="Cyclic"):
        RepairQuery(wire.cache, cycle)
    assert not wire.filters


@pytest.mark.parametrize("version", [0, 1])
async def test_typed_identity(version: int) -> None:
    context = PofContext()
    register_key(context)
    wire = Transport(version, PofSerializer(context))
    encode = wire.serializer.serialize
    keys = [
        True,
        _pof.Int16(1),
        _pof.Int32(1),
        _pof.Int64(1),
        _pof.BigInteger(1),
        _pof.Octet(1),
        _pof.Float32(1.0),
        _pof.Float64(1.0),
        _pof.Float64(0.0),
        _pof.Float64(-0.0),
        _pof.Binary(b"\x00"),
        Key(2**53 + 1, "west"),
    ]
    # Deduplicate identical frames without conflating Java widths.
    task = asyncio.create_task(RepairQuery(wire.cache, Filters.always()).read([*keys, *keys]))
    await asyncio.wait_for(wire.sent.wait(), 1)
    assert wire.filters == [wire.serializer.serialize_control(Filters.for_keys(Filters.always(), keys), query=True)]
    for key in keys:
        wire.row(encode(key), encode(key))
    wire.finish()
    rows = await task
    assert {k: e.value for k, e in rows.items()} == {encode(k): k for k in keys}


async def test_deadline_includes_readiness(wire: Transport) -> None:
    wire.cache.session._wait_for_ready.side_effect = asyncio.Event().wait
    async with request_timeout(0.02):
        with pytest.raises(TimeoutError):
            await RepairQuery(wire.cache, Filters.always()).read(["a"])
    assert not wire.filters and not wire.observers


async def test_interrupted_fallback_cannot_publish_matches(wire: Transport) -> None:
    query = RepairQuery(wire.cache, Filters.always())
    encode = wire.serializer.serialize
    task = asyncio.create_task(query.read([2**32]))
    await asyncio.wait_for(wire.sent.wait(), 1)
    wire.row(encode(2**32), encode(0))
    wire.finish(ConnectionError("incomplete"))
    with pytest.raises(ConnectionError, match="incomplete"):
        await task
    assert wire.filters == [encode(Filters.always())]
    wire.assert_closed()


async def test_cancellation_during_buffered_delivery(wire: Transport) -> None:
    query = RepairQuery(wire.cache, Filters.always())
    task = asyncio.create_task(query.read())
    await asyncio.wait_for(wire.sent.wait(), 1)
    for i in range(128):
        wire.row(wire.serializer.serialize(i), wire.serializer.serialize(i))
    # Cancellation is queued behind a ready consumer with all its rows buffered.
    asyncio.get_running_loop().call_soon(task.cancel)
    wire.finish()
    with pytest.raises(asyncio.CancelledError):
        await task
    wire.assert_closed()


@pytest.mark.parametrize("version", [0, 1])
async def test_noncanonical_pof_key_does_not_imply_absence(version: int) -> None:
    # A lossy application reader cannot reconstruct the original key.
    context = PofContext().register(
        10001,
        Key,
        read=lambda reader: Key(reader.read_int64(0) + 1, "west"),
        write=lambda writer, key: writer.write_int64(0, key.id),
    )
    wire = Transport(version, PofSerializer(context))
    query = RepairQuery(wire.cache, Filters.always())
    task = asyncio.create_task(query.read())
    await asyncio.wait_for(wire.sent.wait(), 1)
    wire.row(wire.serializer.serialize(Key(1, "west")), wire.serializer.serialize(None))
    with pytest.raises(ValueError, match="non-reproducible"):
        await task
    wire.assert_closed()


@pytest.mark.parametrize("version", [0, 1])
async def test_data_only_record_uses_one_filtered_rescan(version: int) -> None:
    wire = Transport(version, PofSerializer())
    predicate = Filters.equals(Extractors.identity(), _pof.Int32(42))
    query = RepairQuery(wire.cache, predicate)
    record = _pof.UserType(10001, 0, ((0, "west"), (1, _pof.Int64(42))))
    keys = (*(_pof.Int16(i) for i in range(256)), record)
    assert list(query.batches(keys)) == [keys]
    task = asyncio.create_task(query.read(keys))
    await asyncio.wait_for(wire.sent.wait(), 1)
    assert wire.filters == [wire.serializer.serialize_control(predicate, query=True)]
    encode = wire.serializer.serialize
    for key in (record, "outside", keys[0]):
        wire.row(encode(key), encode(_pof.Int32(42)))
    wire.finish()
    assert set(await task) == {encode(record), encode(keys[0])}


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("failure", ["cancel", "error", "unexpected"])
async def test_restricted_pof_failure_never_retries_as_scan(version: int, failure: str) -> None:
    wire = Transport(version, PofSerializer())
    key = _pof.Float32(1.0)
    query = RepairQuery(wire.cache, Filters.present())
    task = asyncio.create_task(query.read([key, _pof.Int16(1)]))
    await asyncio.wait_for(wire.sent.wait(), 1)
    assert wire.filters == [
        wire.serializer.serialize_control(Filters.for_keys(Filters.present(), [key, _pof.Int16(1)]), query=True)
    ]
    encode = wire.serializer.serialize
    wire.row(encode(key), encode(False))
    await asyncio.sleep(0)
    assert not task.done()
    error: type[BaseException]
    if failure == "cancel":
        task.cancel()
        error = asyncio.CancelledError
    elif failure == "error":
        wire.finish(ConnectionError("interrupted"))
        error = ConnectionError
    else:
        wire.row(encode(_pof.Float64(1.0)), encode("wrong width"))
        error = ValueError
    with pytest.raises(error):
        await asyncio.wait_for(task, 1)
    wire.assert_closed()
    assert len(wire.filters) == 1
