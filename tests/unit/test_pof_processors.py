# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Pin processor controls in both gRPC protocols to Java, including boxed operands."""

from pathlib import Path
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Filters as F
from coherence import Processors as P
from coherence._pof import Float64, FramingError, Int32, Int64, PofError, UnsupportedType
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, NamedCacheResponse
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from coherence.pof import PofContext
from coherence.processor import PropertyManipulator
from coherence.serialization import PofSerializer
from tests.pof_types import NewAccount, new_context
from tests.processor_controls import Item, register_item
from tests.unit.test_near_invalidation import options, session
from tests.unit.test_pof_controls import factories, unpack


def test_java_processors() -> None:
    context = PofContext()
    register_item(context)
    serializer = PofSerializer(context)
    a, b = factories(serializer)
    item = Item(7, 1)
    controls = {
        "put": P.conditional_put(F.always(), Int64(1)),
        "putNull": P.conditional_put(F.never(), None, True),
        "putAll": P.conditional_put_all(F.always(), {Int32(1): Int64(0), Int64(1): False}),
        "remove": P.conditional_remove(F.always()),
        "removePrevious": P.conditional_remove(F.never(), True),
        "conditional": P.extract().when(F.never()),
        "composite": P.extract().and_then(P.conditional_put(F.always(), False)),
        "nop": P.nop(),
        "preload": P.preload(),
        "touch": P.touch(),
        "update": P.update("score", Int32(0)),
        "updateNested": P.update("nested.score", None),
        "increment": P.increment("score", Int32(0)),
        "multiply": P.multiply("score", Int64(1), True),
        "property": P.increment(PropertyManipulator("Score"), Int32(1), True),
        "isProperty": P.multiply(PropertyManipulator("Score", True), Float64(2.5)),
        "incrementValue": P.increment(None, Int32(1)),
        "versioned": P.versioned_put(item),
        "insert": P.versioned_put(item, True, True),
        "versionedAll": P.versioned_put_all({"a": item}, True),
    }
    path = Path(__file__).parents[1] / "fixtures/pof/ProcessorFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    assert controls.keys() | {"results"} == frames.keys()
    for name, ctrl in controls.items():
        assert a.invoke_request("a", ctrl).processor == frames[name], name
        assert a.invoke_all_request(ctrl, keys={"a"}).processor == frames[name], name
        assert unpack(b.invoke_request("a", ctrl), ExecuteRequest()).agent == frames[name], name
        assert unpack(b.invoke_all_request(ctrl, keys={"a"}), ExecuteRequest()).agent == frames[name], name
    assert serializer.deserialize_result(frames["results"]) == [Int32(1), Int64(2), None, False]


def test_invalid_processor_graphs() -> None:
    serializer = PofSerializer(new_context())
    for item in (
        P.increment("score", 1),
        P.multiply("score", True),
        P.update("score", object()),
        P.conditional_put(F.always(), [P.nop()]),
        P.conditional_put_all(F.never(), {None: "bad"}),
        P.versioned_put(NewAccount("EUR", 5, "Ada")),
        P.versioned_put_all({"a": Item(1, 1)}),
        P.extract().and_then(P.script("n", "js")),
        P.invoke_accessor("toString").when(F.always()),
        P.increment(PropertyManipulator("get()"), Int32(1)),
        P.update("setValue()", Int32(1)),
        P.conditional_remove(F.always(), 1),
    ):
        for factory in factories(serializer):
            with pytest.raises(UnsupportedType):
                factory.invoke_request("a", item)
            with pytest.raises(UnsupportedType):
                factory.invoke_all_request(item, keys={"b"})


def test_result_null_is_not_an_empty_cache_frame() -> None:
    serializer = PofSerializer()
    assert serializer.deserialize_result(b"") is None
    assert serializer.deserialize_result(bytes.fromhex("1564")) is None
    with pytest.raises(FramingError):
        serializer.deserialize(b"")
    with pytest.raises(FramingError):
        serializer.deserialize_result(b"bad")


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_partial_processor_error_releases_fences(version: int) -> None:
    owner = session()
    owner.format = "pof"
    codec = PofSerializer()
    handle: Any = (NamedCacheClientV1 if version else NamedCacheClient)("scores", owner, codec, options())
    handle._events_manager._send = AsyncMock()
    await handle._post_create()
    handle._get_remote = AsyncMock(return_value=Int32(1))
    a, b = Int32(1), Int64(1)
    row = BinaryKeyAndValue(key=codec.serialize(a), value=codec.serialize(Int32(2)))
    try:
        assert await handle.get(a) == await handle.get(b) == Int32(1)
        if version:
            handle._stream_handler.send_proxy_request = AsyncMock()
        else:
            rpc = MagicMock()
            rpc.cancelled.return_value = False

            async def rows() -> AsyncIterator[BinaryKeyAndValue]:
                yield row
                rpc.add_done_callback.call_args.args[0](rpc)
                raise RuntimeError("partial failure")

            iterator = rows()
            rpc.__aiter__.side_effect = lambda: iterator
            handle._client_stub.invokeAll = MagicMock(return_value=rpc)
        stream = await handle.invoke_all(P.increment(None, Int32(1)), keys={a, b})
        if version:
            response = NamedCacheResponse()
            response.message.Pack(row)
            stream._next(response)
        result = await anext(stream)
        assert (result.key, result.value) == (a, Int32(2))
        assert await handle.get(a) == Int32(1)
        assert handle.near_cache_stats.bypasses == 1
        if version:
            stream._err(RuntimeError("partial failure"))
        with pytest.raises(RuntimeError, match="partial failure"):
            await anext(stream)
        assert not handle._near_cache._writes
        handle._get_remote.return_value = Int32(2)
        assert await handle.get(a) == await handle.get(b) == Int32(2)
        assert handle.near_cache_stats.misses == 4
    finally:
        await handle.release()


def test_processor_entries_require_distinct_wire_keys() -> None:
    context = PofContext()
    # The two in-memory keys differ in version but use a score-only key binding.
    context.register(
        10005, Item, read=lambda r: Item(r.read_int32(0), 0), write=lambda w, item: w.write_int32(0, item.score)
    )
    serializer = PofSerializer(context)
    with pytest.raises(PofError, match="Duplicate POF processor key"):
        serializer.serialize_control(P.conditional_put_all(F.always(), {Item(1, 1): "x", Item(1, 2): "y"}))
    with pytest.raises(UnsupportedType, match="Versionable"):
        serializer.serialize_control(P.versioned_put(Item(1, 1)))
    # Registering a different context must not change the original session's contract.
    registered = PofContext()
    register_item(registered)
    assert PofSerializer(registered).serialize_control(P.versioned_put(Item(1, 1)))
    with pytest.raises(UnsupportedType, match="Versionable"):
        serializer.serialize_control(P.versioned_put_all({"x": Item(1, 1)}))
