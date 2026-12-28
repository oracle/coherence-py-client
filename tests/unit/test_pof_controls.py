# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check actual v0/v1 request fields independently of server-side query execution."""

import json
from pathlib import Path
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Aggregators, Extractors, Filters, Processors, _pof
from coherence.cache_service_messages_v1_pb2 import (
    ExecuteRequest,
    IndexRequest,
    MapListenerRequest,
    NamedCacheRequest,
    QueryRequest,
)
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.comparator import SafeComparator
from coherence.filter import BetweenFilter, Filter, MapEventFilter, PredicateFilter
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from coherence.util import RequestFactory, RequestFactoryV1
from tests.pof_controls import controls
from tests.pof_types import Key, NewAccount, new_context, register_key
from tests.unit.pof_manifest import load_manifest


def unpack(dispatcher: Any, message: Any) -> Any:
    cache = NamedCacheRequest()
    assert dispatcher._request.message.Unpack(cache)
    assert cache.message.Unpack(message)
    return message


def factories(serializer: Serializer) -> tuple[RequestFactory, RequestFactoryV1]:
    return RequestFactory("test", "scope", serializer), RequestFactoryV1("test", 1, "scope", serializer, lambda: 2)


def test_requests_match_pinned_java_controls() -> None:
    frames = {v["id"]: bytes.fromhex(v["framedHex"]) for v in load_manifest()["vectors"]}
    c = controls()
    a, b = factories(PofSerializer(new_context()))
    for name in ("identity-extractor", "universal-extractor"):
        assert a.remove_index_request(c[name]).extractor == frames[name]
        assert unpack(b.remove_index_request(c[name]), IndexRequest()).extractor == frames[name]
    for name, vector in (
        ("gt", "greater-identity-ten"),
        ("always-filter", "always-filter"),
        ("equals-filter", "equals-filter"),
    ):
        assert a.keys_request(c[name]).filter == frames[vector]
        assert unpack(b.keys_request(c[name]), QueryRequest()).filter == frames[vector]
    assert a.aggregate_request(c["count"]).aggregator == frames["count-aggregator"]
    assert unpack(b.aggregate_request(c["count"]), ExecuteRequest()).agent == frames["count-aggregator"]
    processor = c["extractor-processor"]
    assert a.invoke_request("a", processor).processor == frames["extractor-processor"]
    assert unpack(b.invoke_request("a", processor), ExecuteRequest()).agent == frames["extractor-processor"]
    for name in (
        "map-event-remove-gt10",
        "map-event-upsert-gt10",
        "map-event-remove-always",
        "map-event-upsert-always",
    ):
        for subscribe in [True, False]:
            assert a.map_listener_request(subscribe, filter=c[name]).filter == frames[name]
            dispatcher, _, _ = b.map_listener_request(subscribe, filter=c[name])
            assert unpack(dispatcher, MapListenerRequest()).keyOrFilter.filter == frames[name]


@pytest.mark.parametrize("serializer", [JSONSerializer(), PofSerializer()])
def test_query_and_index_keep_distinct_comparator(serializer: Serializer) -> None:
    a, b = factories(serializer)
    predicate = Filters.always()
    comparator = SafeComparator("balance")
    extractor = Extractors.extract("balance")
    expected = serializer.serialize_control(comparator)
    for method in ("values_request", "entries_request"):
        first = getattr(a, method)(predicate, comparator)
        second = unpack(getattr(b, method)(predicate, comparator), QueryRequest())
        assert first.filter == second.filter == serializer.serialize_control(predicate)
        assert first.comparator == second.comparator == expected
        for factory in (a, b):
            with pytest.raises(ValueError, match="Filter"):
                getattr(factory, method)(None, comparator)
    v0 = a.add_index_request(extractor, True, comparator)
    v1 = unpack(b.add_index_request(extractor, True, comparator), IndexRequest())
    assert v0.extractor == v1.extractor == serializer.serialize_control(extractor)
    assert v0.comparator == v1.comparator == expected != v1.extractor
    if serializer.format == "json":
        assert json.loads(expected[1:])["@class"] == "comparator.SafeComparator"
    else:
        safe = next(v for v in load_manifest()["vectors"] if v["id"] == "safe-comparator")
        assert a.values_request(predicate, SafeComparator()).comparator.hex() == safe["framedHex"]


@pytest.mark.asyncio
async def test_v0_values_passes_comparator_to_stub() -> None:
    client = MagicMock(active=True)
    client._session._wait_for_ready = AsyncMock()
    serializer = JSONSerializer()
    client._request_factory = factories(serializer)[0]
    comparator = SafeComparator("balance")
    await NamedCacheClient.values(client, Filters.always(), comparator)
    assert client._client_stub.values.call_args.args[0].comparator == serializer.serialize(comparator)


@pytest.mark.parametrize("serializer", [JSONSerializer(), PofSerializer()])
def test_key_set_restricted_to_queries(serializer: Serializer) -> None:
    keys = ["a", "b"]
    predicate = Filters.for_keys(Filters.always(), keys)
    keys.clear()
    a, b = factories(serializer)
    first = a.entries_request(predicate)
    assert first.filter == unpack(b.entries_request(predicate), QueryRequest()).filter
    if serializer.format == "json":
        assert json.loads(first.filter[1:]) == {
            "@class": "filter.InKeySetFilter",
            "keys": ["a", "b"],
            "filter": {"@class": "filter.AlwaysFilter"},
        }
    for factory in (a, b):
        with pytest.raises(ValueError, match="query-only"):
            factory.map_listener_request(True, filter=predicate)
        with pytest.raises(ValueError, match="query-only"):
            factory.aggregate_request(Aggregators.count(), filter=predicate)
        with pytest.raises(ValueError, match="query-only"):
            factory.keys_request(Filters.negate(predicate))


def test_registered_control_operands_and_key_validation() -> None:
    context = new_context()
    register_key(context)
    native = PofSerializer(context)
    key = Key(2**53 + 1, "west")
    account = NewAccount("EUR", 42, "Ada")
    predicate = Filters.for_keys(Filters.equals(Extractors.identity(), account), [key])
    frame = native.serialize_control(predicate, query=True)
    assert native.serialize(account)[1:] in frame and native.serialize_key(key)[1:] in frame
    with pytest.raises(_pof.PofError, match="same POF encoding"):
        native.serialize_control(Filters.for_keys(Filters.always(), [key, key]), query=True)
    with pytest.raises(_pof.UnsupportedType, match="cache key"):
        native.serialize_control(Filters.for_keys(Filters.always(), [None]), query=True)
    with pytest.raises(_pof.UnsupportedType, match="AlwaysFilter"):
        native.serialize(Filters.always())
    with pytest.raises(_pof.UnsupportedType, match="Raw records"):
        native.serialize_control(Filters.equals(Extractors.identity(), _pof.UserType(52, 0, ())))
    with pytest.raises(_pof.UnsupportedType, match="int"):
        native.serialize_control(Filters.greater(Extractors.identity(), 10))
    with pytest.raises(ValueError, match="mask"):
        native.serialize_control(MapEventFilter(0x40))


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_unsupported_control_fails_before_dispatch(version: int) -> None:
    client = MagicMock(active=True)
    client._session._wait_for_ready = AsyncMock()
    client._request_factory = factories(PofSerializer())[version]
    api: Any = NamedCacheClientV1 if version else NamedCacheClient
    with pytest.raises(_pof.UnsupportedType, match="PredicateFilter"):
        await api.entries(client, Filters.negate(PredicateFilter("owner", lambda v: True)))
    with pytest.raises(_pof.UnsupportedType, match="ScriptAggregator"):
        await api.aggregate(client, Aggregators.script("js", "example"))
    with pytest.raises(_pof.UnsupportedType, match="UniversalExtractor"):
        await api.invoke(client, "a", Processors.extract(Extractors.extract("substring", [_pof.Int32(1)])))
    client._client_stub.entrySet.assert_not_called()
    client._client_stub.aggregate.assert_not_called()
    client._client_stub.invoke.assert_not_called()
    client._stream_handler.register_observer.assert_not_called()


@pytest.mark.parametrize("between", [Filters.between, BetweenFilter])
def test_between_bounds(between: Callable[..., Filter]) -> None:
    identity = Extractors.identity()
    path = Path(__file__).parents[1] / "fixtures/pof/BetweenFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    a, b = factories(PofSerializer())
    lower, upper = _pof.Int32(1), _pof.Int32(3)
    for name, predicate in [
        ("inclusive", between(identity, lower, upper)),
        ("inclusive", between(identity, lower, upper, True, True)),
        ("exclusive", between(identity, lower, upper, False, False)),
        ("lowerOnly", between(identity, lower, upper, include_upper_bound=False)),
        ("upperOnly", between(identity, lower, upper, False)),
        ("long", between(identity, _pof.Int64(1), _pof.Int64(3))),
    ]:
        assert a.keys_request(predicate).filter == frames[name]
        assert unpack(b.keys_request(predicate), QueryRequest()).filter == frames[name]

    a, b = factories(JSONSerializer())
    for predicate, left, right in [
        (between(identity, 1, 3), "GreaterEquals", "LessEquals"),
        (between(identity, 1, 3, False, False), "Greater", "Less"),
        (between(identity, 1, 3, True, False), "GreaterEquals", "Less"),
        (between(identity, 1, 3, include_lower_bound=False), "Greater", "LessEquals"),
    ]:
        data = a.keys_request(predicate).filter
        assert data == unpack(b.keys_request(predicate), QueryRequest()).filter
        control = json.loads(data[1:])
        assert control["@class"] == "filter.BetweenFilter"
        assert [(f["@class"], f["value"]) for f in control["filters"]] == [
            (f"filter.{left}Filter", 1),
            (f"filter.{right}Filter", 3),
        ]
