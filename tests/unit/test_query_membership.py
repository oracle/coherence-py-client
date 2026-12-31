# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Check request-owned query and bulk identities before decoding values."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Filters, Processors
from coherence.cache_service_messages_v1_pb2 import NamedCacheResponse
from coherence.client import NamedCacheClient
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_near_invalidation import session
from tests.unit.test_pof_controls import factories


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
@pytest.mark.parametrize("mode", ["keys", "entries", "values", "get_all", "invoke_all"])
@pytest.mark.parametrize("bad", ["foreign", "duplicate"])
async def test_membership_and_valid_prefix(version: int, codec: Any, mode: str, bad: str) -> None:
    predicate = Filters.for_keys(Filters.always(), ["a", "missing"])
    keys = ["a", "foreign" if bad == "foreign" else "a"]
    rows = [BinaryKeyAndValue(key=codec.serialize_key(k), value=codec.serialize(None)) for k in keys]
    if version:
        factory: Any = factories(codec)[1]
        if mode == "get_all":
            result = factory.get_all_request({"a", "missing"})
        elif mode == "invoke_all":
            result = factory.invoke_all_request(Processors.nop(), keys={"a", "missing"})
        else:
            result = getattr(factory, mode + "_request")(predicate)
        for row in rows:
            response = NamedCacheResponse()
            response.message.Pack(BytesValue(value=row.key) if mode == "keys" else row)
            result._next(response)
        result._done()
    else:
        cache: Any = NamedCacheClient("query", session(), codec)
        call = MagicMock()
        call.__aiter__.return_value = iter([BytesValue(value=r.key) for r in rows] if mode == "keys" else rows)
        for rpc in ("keySet", "entrySet", "values", "getAll", "invokeAll"):
            setattr(cache._client_stub, rpc, MagicMock(return_value=call))
        if mode == "get_all":
            result = await cache.get_all({"a", "missing"})
        elif mode == "invoke_all":
            result = await cache.invoke_all(Processors.nop(), keys={"a", "missing"})
        else:
            result = await getattr(cache, mode)(predicate)
    first = await anext(result)
    assert first == "a" if mode == "keys" else first is None if mode == "values" else first.key == "a"
    with pytest.raises(ValueError, match="reply key"):
        await anext(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
async def test_empty_queries_validate_without_dispatch(version: int, codec: Any) -> None:
    from tests.unit.test_streaming import Handler

    predicate = Filters.for_keys(Filters.always(), [])
    factory: Any = factories(codec)[version]
    if version:
        handler = Handler()
        for mode in ("keys", "entries", "values"):
            result = getattr(factory, mode + "_request")(predicate)
            await result.dispatch(handler)
            assert [row async for row in result] == []
        handler.send_proxy_request.assert_not_awaited()
    else:
        cache: Any = NamedCacheClient("query", session(), codec)
        fail = MagicMock(side_effect=AssertionError("empty query dispatched"))
        cache._client_stub.entrySet = cache._client_stub.keySet = cache._client_stub.values = fail
        for mode in ("keys", "entries", "values"):
            assert [row async for row in await getattr(cache, mode)(predicate)] == []
        fail.assert_not_called()


def test_final_json_scope_and_key_before_value() -> None:
    import json

    from coherence import Extractors
    from coherence._query_keys import query_keys

    codec = JSONSerializer()
    raw = (
        b"\x15"
        + json.dumps(
            {"@class": "util.filter.InKeySetFilter", "filter": {"@class": "filter.AlwaysFilter"}, "keys": ["a"]}
        ).encode()
    )
    codec.serialize = MagicMock(return_value=raw)
    factory: Any = factories(codec)[1]
    result = factory.entries_request(Filters.always())
    codec.deserialize = MagicMock(side_effect=AssertionError("foreign value decoded"))
    response = NamedCacheResponse()
    response.message.Pack(BinaryKeyAndValue(key=b'\x15"foreign"', value=b"broken"))
    result._next(response)
    assert isinstance(result._error, ValueError) and "reply key" in str(result._error)
    codec.deserialize.assert_not_called()
    assert query_keys(codec, raw) == (b'\x15"a"',)
    # Selector extraction does not interpret an application's similarly named data field.
    codec = JSONSerializer()
    assert (
        query_keys(codec, codec.serialize_control(Filters.equals(Extractors.identity(), {"keys": ["a"]}), query=True))
        is None
    )
