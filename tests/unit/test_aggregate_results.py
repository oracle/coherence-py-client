# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Keep cache identities distinct from aggregate labels and application values."""

from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Aggregators as A
from coherence import Extractors, pof
from coherence._aggregate_result import aggregate_decoder
from coherence.aggregator import CompositeAggregator
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.extractor import MultiExtractor
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.pof_types import Key, register_key
from tests.unit.test_pof_controls import factories
from tests.unit.test_pof_recorder import response

FIXTURES = Path(__file__).parents[1] / "fixtures/pof"
IDENTITY = Extractors.identity()
REDUCE = A.reduce(IDENTITY)


def decode(codec: Serializer, agent: Any, data: bytes, keys: list[bytes] | None = None) -> Any:
    decoder = aggregate_decoder(codec.serialize_control(agent), codec, keys)
    return codec.deserialize_result(data) if decoder is None else decoder(data)


@pytest.mark.parametrize("native", [False, True])
def test_java_result_pairs(native: bool) -> None:
    rows = (FIXTURES / "AggregateResultFixtures.tsv").read_text().splitlines()
    frames = {name: bytes.fromhex(p if native else j) for name, j, p in (line.split() for line in rows)}
    codec: Serializer = PofSerializer() if native else JSONSerializer()
    number = pof.Int32 if native else int
    total = A.sum(IDENTITY)
    group = A.group_by(IDENTITY, total)
    assert decode(codec, total, frames["sum"]) == Decimal(5)
    assert decode(codec, group, frames["groups"]) == {number(2): Decimal(2), number(3): Decimal(3)}
    assert decode(codec, A.count().and_then(total), frames["composite"]) == [number(2), Decimal(5)]
    assert decode(codec, group, frames["null-sum"]) == {"c": None}
    assert decode(codec, A.group_by(IDENTITY, A.count()), frames["null-key"]) == {None: number(1)}
    long = pof.Int64 if native else int
    big = pof.BigInteger if native else int
    assert codec.deserialize_result(frames["large"]) == [long(2**53), long(2**53 + 1)]
    assert codec.deserialize_result(frames["bigint"]) == [big(2**53 + 1), big(2)]


@pytest.mark.parametrize(
    "entry",
    [
        b'{"key":true},{"key":1}',
        b'{"key":"a"},{"key":"\\u0061"}',
        b'{"key":1},{"key":1.0}',
        b'{"key":1},{"key":1}',
        b'{"key":1,"key":2}',
        b'{"key":1.00000000000000001}',
        b'{"key":-0}',
        b'{"key":{"id":1,"tenant":"east"}}',
        b'{"key":{"@class":"math.BigInt","value":"1"}}',
        b'{"value":"a"}',
        b'{"key":null}',
        rb'{"key":"\ud800"}',
        b"false",
    ],
)
def test_bad_key_fails_the_whole_map(entry: bytes) -> None:
    data = b'\x15{"entries":[{"key":"first","value":7},' + entry + b"]}"
    with pytest.raises(ValueError):
        decode(JSONSerializer(), REDUCE, data)


def test_null_labels_and_projections_are_distinct_from_missing_keys() -> None:
    codec = JSONSerializer()
    child = A.priority(REDUCE).and_then(A.count())
    frame = b'\x15{"entries":[{"value":[{"entries":[{"key":"\\u0061"}]},1]}]}'
    assert decode(codec, A.group_by(IDENTITY, child), frame, [b'\x15"a"']) == {None: [{"a": None}, 1]}
    with pytest.raises(ValueError, match="Unexpected"):
        decode(codec, A.group_by(IDENTITY, child), frame, [])
    with pytest.raises(ValueError, match="colliding"):
        decode(codec, A.group_by(IDENTITY, A.count()), b'\x15{"entries":[{"key":true},{"key":1}]}')
    with pytest.raises(ValueError, match="composite"):
        decode(codec, child, b"\x15[1]")
    # Null-map rules only apply to aggregate maps. Keep conversions inside ordinary values.
    large = b'\x15{"entries":[{"key":9007199254740993,"value":[1.0E-8,{"@class":"math.BigDec","value":"4.1"}]}]}'
    assert decode(codec, REDUCE, large) == {2**53 + 1: [1e-8, Decimal("4.1")]}


def test_nested_pof_checks_the_embedded_key_bytes() -> None:
    ctx = pof.PofContext()
    register_key(ctx)
    codec = PofSerializer(ctx)
    rows = (FIXTURES / "KeyIdentityFixtures.hex").read_text().splitlines()
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in rows)}
    plan = A.priority(A.group_by(IDENTITY, A.count().and_then(REDUCE)))
    prefix = bytes.fromhex("155b0164550241015b01")  # group null -> [1, {key: null}]
    bad = prefix + frames["boxed1"][1:] + b"\x64"
    good = prefix + frames["primitive1"][1:] + b"\x64"
    with pytest.raises(pof.PofError, match="non-reproducible"):
        decode(codec, plan, bad)
    with pytest.raises(ValueError, match="Unexpected"):
        decode(codec, plan, good, [frames["boxed1"]])
    assert decode(codec, plan, good, [frames["primitive1"]]) == {None: [pof.Int32(1), {Key(1, "west"): None}]}
    with pytest.raises(pof.PofError, match="Trailing"):
        decode(codec, plan, good + b"\x40")
    for malformed in ("1564", "155b016464", "155b014101", "1555014101"):
        with pytest.raises(pof.PofError):
            decode(codec, REDUCE, bytes.fromhex(malformed))
    assert decode(codec, REDUCE, bytes.fromhex("15110040")) == {}


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.asyncio
async def test_frozen_nested_reducer_and_key_selection(version: int, native: bool) -> None:
    codec: Serializer = PofSerializer() if native else JSONSerializer()
    agent = A.count().and_then(A.priority(REDUCE))
    keys = {"a"}
    frame = bytes.fromhex("15550241015b014e016264") if native else b'\x15[1,{"entries":[{"key":"b"}]}]'
    v0, v1 = factories(codec)

    def change() -> None:
        keys.add("b")
        agent.aggregators.clear()

    if version:
        call = v1.aggregate_request(agent, keys=keys)
        change()
        with pytest.raises(ValueError, match="Unexpected"):
            call._next(response(frame))
    else:
        client = MagicMock(active=True)
        client._serializer = codec
        client._session._wait_for_ready = AsyncMock()
        client._request_factory = v0

        async def aggregate(request: object) -> BytesValue:
            change()
            return BytesValue(value=frame)

        client._client_stub.aggregate = aggregate
        with pytest.raises(ValueError, match="Unexpected"):
            await NamedCacheClient.aggregate(client, agent, keys=keys)


def test_error_supersedes_provisional_reduction() -> None:
    _, v1 = factories(JSONSerializer())
    call = v1.aggregate_request(REDUCE)
    call._next(response(b'\x15{"entries":[{"key":true,"value":7}]}'))
    call._err(RuntimeError("remote failure"))
    with pytest.raises(RuntimeError, match="remote failure"):
        call.result()


def test_pof_scalar_keys_retain_their_identity() -> None:
    codec = PofSerializer()
    keys = (
        pof.Binary(b"abc"),
        pof.Float32(-0.0),
        pof.Float64(-0.0),
        pof.Float32(float("nan")),
        pof.Float64(float("nan")),
    )
    expected = {k: None for k in keys}
    frames = codec.serialize_keys(keys)
    result = decode(codec, REDUCE, codec.serialize(expected), frames)
    assert result == expected
    assert codec.serialize_keys(result) == frames


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_empty_reducer_requires_successful_response(version: int) -> None:
    """A service failure neither becomes an empty map nor triggers a second request."""
    codec = JSONSerializer()
    client = MagicMock(active=True)
    client._serializer = codec
    client._session._wait_for_ready = AsyncMock()
    client._request_factory = factories(codec)[version]
    failure = RuntimeError("remote serialization failure")
    empty = b'\x15{"@class":"util.LiteMap","entries":[]}'
    if version:
        handler = client._stream_handler

        async def reply(request: Any) -> None:
            observer = handler.register_observer.call_args.args[0]
            assert observer.id == request.id
            observer._next(response(empty))
            if send.await_count == 1:
                observer._err(failure)
            else:
                observer._done()

        send = handler.send_proxy_request = AsyncMock(side_effect=reply)
        aggregate = NamedCacheClientV1.aggregate
    else:
        send = client._client_stub.aggregate = AsyncMock(side_effect=[failure, BytesValue(value=empty)])
        aggregate = NamedCacheClient.aggregate
    with pytest.raises(RuntimeError) as caught:
        await aggregate(client, REDUCE, keys=set())
    assert caught.value is failure
    send.assert_awaited_once()
    assert await aggregate(client, REDUCE, keys=set()) == {}
    assert send.await_count == 2


def test_empty_reducers_in_composite() -> None:
    agent = CompositeAggregator([A.priority(REDUCE), A.reduce(MultiExtractor([IDENTITY, IDENTITY])), A.count()])
    empty = b'{"@class":"util.LiteMap","entries":[]}'
    start = b"\x15[" + empty + b","
    assert decode(JSONSerializer(), agent, start + empty + b",0]", []) == [{}, {}, 0]
    for bad in (b"null", b"{}", b'{"entries":null}', b'{"entries":[{"key":"unrequested"}]}'):
        with pytest.raises(ValueError):
            decode(JSONSerializer(), agent, start + bad + b",0]", [])
