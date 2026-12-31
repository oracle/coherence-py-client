# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare aggregate requests and results with Java NumericFixtures and DecimalFixtures."""

import json
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

from coherence import Aggregators as A
from coherence import Comparator, Extractors
from coherence.aggregator import EntryAggregator
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest
from coherence.comparator import ChainedComparator, ExtractorComparator, InverseComparator, SafeComparator
from coherence.pof import BigDecimal, Float64, Int64, UnsupportedType
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories, unpack

IDENTITY = Extractors.identity()
PRIMITIVES: dict[str, EntryAggregator[Any]] = {
    "longSum": A.long_sum(IDENTITY),
    "longMin": A.long_min(IDENTITY),
    "longMax": A.long_max(IDENTITY),
    "doubleSum": A.double_sum(IDENTITY),
    "doubleAverage": A.double_average(IDENTITY),
    "doubleMin": A.double_min(IDENTITY),
    "doubleMax": A.double_max(IDENTITY),
}


def test_java_numeric_frames() -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/NumericFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    codec = PofSerializer()
    v0, v1 = factories(codec)
    controls = {
        **PRIMITIVES,
        "comparableMin": A.min(IDENTITY, InverseComparator()),
        "comparableMax": A.max(IDENTITY, InverseComparator()),
    }
    assert frames.keys() == controls.keys() | {"sumResult", "overflowResult", "averageResult"}
    for name, agent in controls.items():
        assert v0.aggregate_request(agent).aggregator == frames[name]
        assert unpack(v1.aggregate_request(agent), ExecuteRequest()).agent == frames[name]
    assert codec.deserialize_result(frames["sumResult"]) == Int64(2**61 + 1)
    assert codec.deserialize_result(frames["overflowResult"]) == Int64(-(2**63))
    assert codec.deserialize_result(frames["averageResult"]) == Float64(-0.75)


DECIMAL_EXTREMA = {"min": A.decimal_min(IDENTITY), "max": A.decimal_max(IDENTITY)}


def test_java_decimal_frames() -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/DecimalFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    codec = PofSerializer()
    v0, v1 = factories(codec)
    controls = {**DECIMAL_EXTREMA, "sum": A.sum(IDENTITY), "average": A.average(IDENTITY)}
    expected = {"large": "9007199254740993.00", "total": "9007199254740993.01", "third": "0.33333333"}
    assert frames.keys() == controls.keys() | expected.keys()
    for name, agent in controls.items():
        assert v0.aggregate_request(agent).aggregator == frames[name]
        assert unpack(v1.aggregate_request(agent), ExecuteRequest()).agent == frames[name]
    with localcontext() as context:
        context.prec = 3
        for name, number in expected.items():
            result = codec.deserialize_result(frames[name])
            assert isinstance(result, Decimal) and result.as_tuple() == Decimal(number).as_tuple()
            stored = codec.deserialize(frames[name])
            assert isinstance(stored, BigDecimal) and stored.value.as_tuple() == result.as_tuple()


@pytest.mark.parametrize("factory", [A.decimal_min, A.decimal_max])
def test_decimal_extractor(factory: Any) -> None:
    encode = PofSerializer().serialize_control
    assert encode(factory("order.amount")) == encode(factory(Extractors.extract("order.amount")))
    with pytest.raises(TypeError, match="extractor"):
        factory(None)
    agent = factory("amount")
    agent.extractor = None
    with pytest.raises(UnsupportedType, match="extractor"):
        encode(A.priority(agent))


@pytest.mark.parametrize("factory,alias", [(A.sum, "BigDecimalSum"), (A.average, "BigDecimalAverage")])
def test_json_decimal_defaults(factory: Any, alias: str) -> None:
    assert json.loads(JSONSerializer().serialize_control(factory(IDENTITY))[1:])["@class"] == "aggregator." + alias


POF_ONLY = {**PRIMITIVES, **DECIMAL_EXTREMA}


@pytest.mark.parametrize("agent", POF_ONLY.values(), ids=POF_ONLY.keys())
def test_numeric_controls_require_pof(agent: EntryAggregator[Any]) -> None:
    for control in (agent, A.group_by(IDENTITY, agent), A.priority(agent), A.count().and_then(agent)):
        for factory in factories(JSONSerializer()):
            with pytest.raises(TypeError, match="requires a POF session"):
                factory.aggregate_request(control)
        PofSerializer().serialize_control(control)
    with pytest.raises(UnsupportedType):
        PofSerializer().serialize(agent)


def test_numeric_extractor() -> None:
    encode = PofSerializer().serialize_control
    assert encode(A.long_sum("account.balance")) == encode(A.long_sum(Extractors.extract("account.balance")))
    with pytest.raises(TypeError, match="extractor"):
        A.double_min(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(("factory", "alias"), [(A.min, "ComparableMin"), (A.max, "ComparableMax")])
def test_json_extrema(factory: Any, alias: str) -> None:
    codec = JSONSerializer()
    natural = factory("name")
    original = json.loads(codec.serialize_control(natural)[1:])
    assert original["@class"] == "aggregator." + alias
    assert "comparator" not in original
    agent = factory("name", comparator=InverseComparator())
    expected = dict(original, comparator={"@class": "comparator.InverseComparator", "comparator": None})
    v0, v1 = factories(codec)
    assert json.loads(v0.aggregate_request(agent).aggregator[1:]) == expected
    assert json.loads(unpack(v1.aggregate_request(agent), ExecuteRequest()).agent[1:]) == expected


def test_extrema_comparator_requires_an_extraction() -> None:
    with pytest.raises(TypeError, match="extractor"):
        A.max(None, InverseComparator())  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [Comparator(), InverseComparator(Comparator()), "order", False])
def test_unsupported_extrema_comparator(bad: Any) -> None:
    with pytest.raises(TypeError, match="comparator"):
        A.min(IDENTITY, bad)


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_revalidate_nested_extrema(codec: Any) -> None:
    child = ExtractorComparator("length()")
    order = SafeComparator(ChainedComparator([child, InverseComparator()]))
    agent = A.priority(A.count().and_then(A.max(IDENTITY, order)))
    codec.serialize_control(agent)
    child.extractor = Extractors.key()
    with pytest.raises(ValueError, match="extractor"):
        codec.serialize_control(agent)
    order.comparator = order
    with pytest.raises(ValueError, match="nesting"):
        codec.serialize_control(agent)
    order.comparator = Comparator()
    with pytest.raises(TypeError, match="comparator"):
        codec.serialize_control(agent)
