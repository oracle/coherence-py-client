# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Partition restrictions on both request factories and v0 streaming callbacks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Aggregators, Extractors, Filters, Processors, pof
from coherence.cache_service_messages_v1_pb2 import QueryRequest
from coherence.client import NamedCacheClient
from coherence.messages_pb2 import Entry
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.association import ID, Child, Routed, register_routes
from tests.unit.test_pof_controls import factories, unpack


def test_association_frames_and_registered_anchors() -> None:
    context = pof.PofContext()
    register_routes(context)
    codec = PofSerializer(context)
    a, b = factories(codec)
    frames = dict(row.split() for row in Path("tests/fixtures/pof/AssociationFixtures.hex").read_text().splitlines())
    keys: dict[str, Any] = dict(
        String="anchor",
        Boolean=False,
        Integer0=pof.Int32(0),
        Integer1=pof.Int32(1),
        Long=pof.Int64(1),
        Child=Child("anchor", ID),
        Routed=Routed(17, ID),
    )
    assert keys.keys() == frames.keys()
    base = Filters.greater(Extractors.identity(), pof.Int32(10))
    for kind, key in keys.items():
        expected = bytes.fromhex(frames[kind])
        assert expected.endswith(codec.serialize_key(key)[1:] + b"\x40")
        for query in (base.associated_with(key), Filters.associated_with(base, key)):
            for factory in (a.keys_request, a.values_request, a.entries_request):
                assert factory(query).filter == expected
            for request in (b.keys_request(query), b.values_request(query), b.entries_request(query)):
                assert unpack(request, QueryRequest()).filter == expected


@pytest.mark.parametrize("key", ["anchor", False, 0, 1])
def test_json_association(key: Any) -> None:
    codec = JSONSerializer()
    a, b = factories(codec)
    query = Filters.always().associated_with(key)
    expected = {"@class": "filter.KeyAssociatedFilter", "filter": {"@class": "filter.AlwaysFilter"}, "hostKey": key}
    wire = a.keys_request(query).filter
    assert json.loads(wire[1:]) == expected
    assert wire.endswith(codec.serialize_key(key)[1:] + b"}")
    assert wire == a.values_request(query).filter == a.entries_request(query).filter
    for request in (b.keys_request(query), b.values_request(query), b.entries_request(query)):
        assert unpack(request, QueryRequest()).filter == wire


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_restriction_only_at_root_of_query(codec: Serializer) -> None:
    base = Filters.always()
    query = base.associated_with("host")
    with pytest.raises(ValueError):
        base.associated_with(None)
    with pytest.raises(ValueError):
        base.associated_with(["a"])
    for child in (query, Filters.for_keys(base, ["b"]), Filters.event(base), base.And(Filters.negate(query))):
        with pytest.raises(ValueError):
            child.associated_with("host")
    for factory in factories(codec):
        for nested in (base.And(query), Filters.negate(query), Filters.for_keys(query, ["b"])):
            with pytest.raises(ValueError, match="query-only"):
                factory.entries_request(nested)
        with pytest.raises(ValueError, match="query-only"):
            factory.map_listener_request(True, filter=query)
        with pytest.raises(ValueError, match="query-only"):
            factory.aggregate_request(Aggregators.count(), filter=query)
        with pytest.raises(ValueError, match="query-only"):
            factory.invoke_all_request(Processors.nop(), filter=query)
        with pytest.raises(ValueError, match="query-only"):
            factory.invoke_request("k", Processors.conditional_remove(query))
    query.filter = Filters.event(base)
    with pytest.raises(ValueError):
        codec.serialize_control(query, query=True)


def test_reject_unsupported_keys_and_decorations() -> None:
    context = pof.PofContext()
    register_routes(context)
    codec = PofSerializer(context)
    key = Child("anchor", ID)
    for unsupported in (b"x", pof.Int32Array((1,)), pof.Compact(pof.Int32(1))):
        with pytest.raises((pof.PofError, ValueError)):
            codec.serialize_control(Filters.always().associated_with(unsupported), query=True)
    for unregistered in (PofSerializer(pof.PofContext()), JSONSerializer()):
        with pytest.raises((TypeError, pof.PofError)):
            unregistered.serialize_control(Filters.always().associated_with(key), query=True)
    decorated = b"\x0d\x11" + codec.serialize_key(key)
    with pytest.raises(pof.PofError):
        codec.deserialize_key(decorated)
    with pytest.raises(pof.PofError):
        codec.serialize_control(Filters.always().associated_with(decorated), query=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["keys", "values", "entries"])
async def test_v0_distinct_wire_keys_keep_equal_values_and_errors(operation: str) -> None:
    cache = MagicMock(active=True)
    cache._session._wait_for_ready = AsyncMock()
    codec = PofSerializer()
    cache._request_factory = factories(codec)[0]
    keys = [pof.Int32(1), pof.Int64(1)]

    async def stream() -> Any:
        for key in [*keys, keys[0]]:
            wire = codec.serialize_key(key)
            if operation == "keys":
                yield BytesValue(value=wire)
            else:
                yield Entry(key=wire, value=codec.serialize(False))
        raise ConnectionError("interrupted")

    stub = cache._client_stub
    call = stub.keySet if operation == "keys" else stub.entrySet
    call.return_value = stream()
    query = Filters.always().associated_with("a")
    rows = await getattr(NamedCacheClient, operation)(cache, query)
    for key in keys:
        row = await anext(rows)
        if operation == "entries":
            assert (row.key, row.value) == (key, False)
        else:
            assert row == (key if operation == "keys" else False)
    with pytest.raises(ConnectionError, match="interrupted"):
        await anext(rows)
    call.assert_called_once()


@pytest.mark.asyncio
async def test_early_close_cancels_only_the_associated_query() -> None:
    cache = MagicMock(active=True)
    cache._session._wait_for_ready = AsyncMock()
    cache._request_factory = factories(JSONSerializer())[0]
    rpc = cache._client_stub.entrySet.return_value
    rpc.done.return_value = False
    rows = await NamedCacheClient.values(cache, Filters.always().associated_with("anchor"))
    await rows.aclose()  # type: ignore[attr-defined]
    rpc.cancel.assert_called_once()
    cache._client_stub.values.assert_not_called()
