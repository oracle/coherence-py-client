# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Result contracts follow submitted bytes, including application encoders."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jsonpickle.handlers
import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Aggregators as A
from coherence import Extractors as E
from coherence import pof
from coherence.aggregator import EntryAggregator
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_pof_controls import factories
from tests.unit.test_pof_recorder import response


class EncodedAggregate(EntryAggregator[Any]):
    def __init__(self, node: Any):
        super().__init__()
        self.node = node


class AggregateHandler(jsonpickle.handlers.BaseHandler):
    def flatten(self, obj: EncodedAggregate, data: Any) -> Any:
        return obj.node


@pytest.fixture(autouse=True)
def handler() -> Any:
    jsonpickle.handlers.register(EncodedAggregate, AggregateHandler)
    yield
    jsonpickle.handlers.unregister(EncodedAggregate)


def encoded(agent: Any, codec: Serializer) -> Any:
    if codec.format == "pof":
        return agent
    frame = codec.serialize_control(agent)
    control = EncodedAggregate(json.loads(frame[1:]))
    assert codec.serialize_control(control) == frame
    return control


async def invoke(version: int, codec: Serializer, agent: Any, frame: bytes) -> Any:
    factory = factories(codec)[version]
    if version:
        call = factory.aggregate_request(agent, keys={"a"})
        call._next(response(frame))
        call._done()
        return call.result()
    client = MagicMock(active=True)
    client._serializer = codec
    client._session._wait_for_ready = AsyncMock()
    client._request_factory = factory
    client._client_stub.aggregate = AsyncMock(return_value=BytesValue(value=frame))
    return await NamedCacheClient.aggregate(client, agent, keys={"a"})


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize(
    "agent,frame",
    [
        (A.count().and_then(A.count()), b"\x15[1]"),
        (A.reduce(E.identity()), b'\x15{"entries":[{"key":"b"}]}'),
        (A.reduce(E.identity()), b'\x15{"entries":[{"key":"a"},{"key":"\\u0061"}]}'),
        (A.reduce(E.identity()), b'\x15{"@class":"example.Opaque"}'),
    ],
)
@pytest.mark.asyncio
async def test_encoded_known_aliases_cannot_bypass_validation(version: int, agent: Any, frame: bytes) -> None:
    codec = JSONSerializer()
    with pytest.raises(ValueError):
        await invoke(version, codec, encoded(agent, codec), frame)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.asyncio
async def test_reducer_scope_is_shared_by_groups_not_composite_children(version: int, native: bool) -> None:
    codec: Serializer = PofSerializer() if native else JSONSerializer()
    number = pof.Int32 if native else int
    row = {"a": number(7)}
    reduce = A.reduce(E.identity())
    grouped = A.group_by(E.identity(), A.priority(reduce))

    def map_frame(value: Any) -> bytes:
        if native:
            return codec.serialize(value)

        def maps(item: Any) -> Any:
            if isinstance(item, dict):
                return {"entries": [{"key": key, "value": maps(v)} for key, v in item.items()]}
            if isinstance(item, list):
                return [maps(v) for v in item]
            return item

        return b"\x15" + json.dumps(maps(value)).encode()

    with pytest.raises(ValueError, match="Duplicate"):
        await invoke(version, codec, encoded(grouped, codec), map_frame({"left": row, "right": row}))
    # Reusing the same Python reducer instance still creates independent submitted children.
    assert await invoke(version, codec, encoded(reduce.and_then(reduce), codec), map_frame([row, row])) == [
        row,
        row,
    ]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.asyncio
async def test_all_raw_shapes_and_keys_precede_application_decoding(version: int, native: bool) -> None:
    codec: Any = PofSerializer() if native else JSONSerializer()
    agent = A.count().and_then(A.reduce(E.identity()))
    number = pof.Int32 if native else int
    frame = codec.serialize([number(1), {"b": None}]) if native else b'\x15[1,{"entries":[{"key":"b"}]}]'
    control = encoded(agent, codec)
    keys = codec.serialize_keys(["a"])
    codec.serialize_keys = lambda _: keys
    codec.deserialize_result = MagicMock(side_effect=AssertionError("application value decoder ran"))
    codec.deserialize_key = MagicMock(side_effect=AssertionError("application key decoder ran"))
    with pytest.raises(ValueError, match="Unexpected"):
        await invoke(version, codec, control, frame)
    codec.deserialize_result.assert_not_called()
    codec.deserialize_key.assert_not_called()


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_nullable_groups_empty_maps_and_opaque_leaves_remain_supported(version: int) -> None:
    codec = JSONSerializer()
    reduce = A.reduce(E.identity())
    agent = encoded(A.group_by(E.identity(), A.count().and_then(reduce)), codec)
    frame = b'\x15{"entries":[{"value":[1,{"entries":[{"key":"a"}]}]}]}'
    assert await invoke(version, codec, agent, frame) == {None: [1, {"a": None}]}
    assert await invoke(version, codec, encoded(reduce, codec), b'\x15{"@class":"util.LiteMap","entries":[]}') == {}
    opaque = EncodedAggregate({"@class": "example.Opaque"})
    assert await invoke(version, codec, opaque, b"\x15[1,null]") == [1, None]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_key_encoding_cannot_change_the_submitted_result_contract(version: int) -> None:
    codec = JSONSerializer()
    agent = A.count().and_then(A.count())
    serialize = codec.serialize_keys

    def keys(values: Any) -> list[bytes]:
        agent.aggregators.clear()
        return serialize(values)

    codec.serialize_keys = keys  # type: ignore[method-assign]
    assert await invoke(version, codec, agent, b"\x15[1,1]") == [1, 1]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_registered_pof_reader_waits_for_all_raw_key_checks(version: int) -> None:
    class Value:
        pass

    read = MagicMock(side_effect=AssertionError("application reader ran"))
    context = pof.PofContext().register(19001, Value, read=read, write=lambda writer, value: None)
    codec = PofSerializer(context)
    frame = codec.serialize([Value(), {"b": None}])
    with pytest.raises(ValueError, match="Unexpected"):
        await invoke(version, codec, A.count().and_then(A.reduce(E.identity())), frame)
    read.assert_not_called()


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_readiness_cannot_change_the_owned_request(version: int) -> None:
    codec = JSONSerializer()
    agent = A.count().and_then(A.count())
    client = MagicMock(active=True)
    client._serializer = codec
    client._request_factory = factories(codec)[version]
    client._session._wait_for_ready = AsyncMock(side_effect=lambda: agent.aggregators.clear())
    if version:

        async def send(request: Any) -> None:
            observer = client._stream_handler.register_observer.call_args.args[0]
            observer._next(response(b"\x15[1,1]"))
            observer._done()

        client._stream_handler.send_proxy_request = AsyncMock(side_effect=send)
        aggregate = NamedCacheClientV1.aggregate
    else:
        client._client_stub.aggregate = AsyncMock(return_value=BytesValue(value=b"\x15[1,1]"))
        aggregate = NamedCacheClient.aggregate
    assert await aggregate(client, agent) == [1, 1]
    assert not agent.aggregators
