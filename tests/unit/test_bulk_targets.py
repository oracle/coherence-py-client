# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check actual requests and streaming terminals on both cache protocols."""

import json
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Aggregators, Filters, MapEntry, NearCacheOptions, Processors
from coherence._near import NearCache
from coherence.cache_service_messages_v1_pb2 import NamedCacheResponse, PutAllRequest
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue, CollectionOfBytesValues
from coherence.serialization import JSONSerializer, proxy
from tests.unit.test_near_invalidation import options, session
from tests.unit.test_pof_controls import factories, unpack


@proxy("bulk.Id")
class Id:
    """Two instances with the same fields survive in a Python dict or set."""

    def __init__(self, number: int) -> None:
        self.id = number


@proxy("bulk.Lossy")
class Lossy(Id):
    def __init__(self, number: int, tenant: str):
        super().__init__(number)
        self.tenant = tenant

    def __getstate__(self) -> dict[str, int]:
        return {"id": self.id}


def test_dropped_public_field_is_rejected_even_for_one_target() -> None:
    codec = JSONSerializer()
    key = Lossy(1, "east")
    # This is the ordinary application encoding. Even a successful byte
    # round trip would not detect that the encoder dropped tenant.
    assert json.loads(codec.serialize(key)[1:]) == {"@class": "bulk.Lossy", "id": 1}
    for factory in factories(codec):
        with pytest.raises(ValueError, match="Lossy"):
            factory.get_all_request({key})
        with pytest.raises(ValueError, match="Lossy"):
            factory.invoke_all_request(Processors.versioned_put_all({key: 1}))


@pytest.mark.parametrize("version", [0, 1])
def test_wire_targets(version: int) -> None:
    codec = JSONSerializer()
    factory: Any = factories(codec)[version]
    a, b = Id(7), Id(7)
    keys = {a, b}
    assert len(keys) == 2
    request = factory.get_all_request(keys)
    frames = unpack(request, CollectionOfBytesValues()).values if version else request.key
    assert list(frames) == [codec.serialize_key(a)]
    data = {a: 7, b: 31}
    for action in (
        lambda: factory.put_all_request(data),
        lambda: factory.invoke_all_request(Processors.nop(), keys=keys),
        lambda: factory.aggregate_request(Aggregators.count(), keys=keys),
        lambda: factory.entries_request(Filters.for_keys(Filters.always(), [a, b])),
        lambda: factory.invoke_all_request(Processors.conditional_put_all(Filters.always(), data)),
        lambda: factory.invoke_all_request(Processors.nop().and_then(Processors.versioned_put_all(data))),
    ):
        with pytest.raises(ValueError, match="Duplicate JSON bulk key"):
            action()
    request = factory.put_all_request({1: "first", "1": "second", 2**53 + 1: True})
    entries = unpack(request, PutAllRequest()).entries if version else request.entry
    assert [(r.key, r.value) for r in entries] == [
        (b"\x151", b'\x15"first"'),
        (b'\x15"1"', b'\x15"second"'),
        (b"\x159007199254740993", b"\x15true"),
    ]


def test_nested_targets_keep_types_and_order() -> None:
    codec = JSONSerializer()
    a, b = Id(1), Id(1)
    b.tenant = "east"  # type: ignore[attr-defined]
    entries: dict[Any, Any] = {1: True, "1": False, a: "a", b: "b", 2**70: None}
    proposals: dict[Any, Any] = {k: {"@version": 1, "data": v} for k, v in entries.items()}
    for agent, targets in [
        (Processors.conditional_put_all(Filters.always(), entries), entries),
        (Processors.versioned_put_all(proposals, True, True), proposals),
    ]:
        control = Processors.nop().and_then(agent)
        raw = json.loads(codec.serialize_control(control)[1:])["processors"][1]
        assert raw["entries"]["entries"] == [
            {"key": json.loads(codec.serialize_key(k)[1:]), "value": v} for k, v in targets.items()
        ]
        if targets is proposals:
            assert raw["insert"] and raw["return"] and "allowInsert" not in raw
        assert agent.entries is targets


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_rejected_mutations_never_dispatch_or_evict(version: int) -> None:
    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("bulk", session(), JSONSerializer(), options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    send = MagicMock(side_effect=AssertionError("unexpected dispatch"))
    if version:
        cache._stream_handler.send_proxy_request = send
    else:
        cache._client_stub.putAll = cache._client_stub.invokeAll = send
    cache._get_remote = AsyncMock(return_value=7)
    try:
        a, b = Id(1), Id(1)
        assert await cache.get(a) == 7
        with pytest.raises(ValueError, match="Duplicate"):
            await cache.put_all({a: 31, b: 42})
        with pytest.raises(ValueError, match="Duplicate"):
            await cache.invoke_all(Processors.nop(), keys={a, b})
        with pytest.raises(ValueError, match="Duplicate"):
            await cache.invoke_all(Processors.conditional_put_all(Filters.always(), {a: 31, b: 42}))
        assert await cache.get(b) == 7
        cache._get_remote.assert_awaited_once()
        send.assert_not_called()
    finally:
        await cache.release()


@pytest.mark.parametrize("bad", [None, float("inf"), float("nan"), "\udc00"])
def test_lossy_single_target(bad: Any) -> None:
    for factory in factories(JSONSerializer()):
        with pytest.raises(ValueError):
            factory.get_all_request({bad})
        with pytest.raises(ValueError):
            factory.put_all_request({bad: 42})


async def stream(version: int, mode: str, keys: set[Any], replies: list[bytes]) -> Any:
    codec = JSONSerializer()
    rows = [BinaryKeyAndValue(key=k, value=codec.serialize(i)) for i, k in enumerate(replies)]
    selection = keys if mode != "filter" else None
    if version:
        _, factory = factories(codec)
        call = (
            factory.get_all_request(keys)
            if mode == "read"
            else factory.invoke_all_request(Processors.nop(), keys=selection)
        )
        keys.add("unexpected")
        for row in rows:
            reply = NamedCacheResponse()
            reply.message.Pack(row)
            call._next(reply)
        call._done()
        return call
    cache = NamedCacheClient("bulk", session(), codec)
    rpc = MagicMock()
    rpc.__aiter__.return_value = iter(rows)
    cache._client_stub.getAll = cache._client_stub.invokeAll = MagicMock(return_value=rpc)
    result = await cache.get_all(keys) if mode == "read" else await cache.invoke_all(Processors.nop(), keys=selection)
    keys.add("unexpected")
    return result


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("mode", ["read", "invoke", "filter"])
@pytest.mark.parametrize(
    "bad",
    [
        b'\x15"\\u0061"',
        b"",
        b"\x15null",
        b'\x15"\\ud800"',
        b'\x15{"id":1,"id":2}',
        b'\x15{"@class":"math.BigInt","value":"1"}',
        b"\x151.00000000000000001",
    ],
)
@pytest.mark.asyncio
async def test_terminal_after_valid_rows(version: int, mode: str, bad: bytes) -> None:
    result = await stream(version, mode, {"a", 1}, [b'\x15"a"', bad, b"\x151"])
    assert (await anext(result)).key == "a"
    with pytest.raises(ValueError):
        await anext(result)
    with pytest.raises(StopAsyncIteration):
        await anext(result)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("mode", ["read", "invoke"])
@pytest.mark.asyncio
async def test_exact_membership_and_omissions(version: int, mode: str) -> None:
    for bad in (b'\x15"unexpected"', b"\x15true", b'\x15{"@class":"bulk.Id","id":1,"tenant":"east"}'):
        result = await stream(version, mode, {Id(1), 1}, [bad])
        with pytest.raises(ValueError, match="Unexpected"):
            await anext(result)
    frames = [b'\x15"\\u0061"', b"\x159007199254740992", b"\x159007199254740993"]
    rows = await stream(version, mode, {"a", "missing", 2**53, 2**53 + 1}, frames)
    assert [(r.key, r.value) async for r in rows] == [("a", 0), (2**53, 1), (2**53 + 1, 2)]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_failed_batch_has_no_near_admission(version: int) -> None:
    codec = JSONSerializer()
    near: NearCache[Any, int] = NearCache("bulk", NearCacheOptions(high_units=5, mode="invalidate"), codec)
    a, b = Id(1), Id(1)
    frame = codec.serialize_key(a)

    async def fetch(keys: set[Any]) -> AsyncIterator[MapEntry[Any, int]]:
        assert len(keys) == 1
        return await stream(version, "read", keys, [frame, frame])

    with pytest.raises(ValueError, match="duplicate"):
        await near.read_all({a, b}, lambda: True, fetch)
    assert not near.storage and not near._fills
    success = AsyncMock(return_value=await stream(version, "read", {a}, [frame]))
    for _ in range(2):
        rows = await near.read_all({a, b}, lambda: True, success)
        assert [(r.key.id, r.value) async for r in rows] == [(1, 0)]
    success.assert_awaited_once()
